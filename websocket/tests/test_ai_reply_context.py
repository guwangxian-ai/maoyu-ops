"""Real isolated SQL queries and captured prompts; no model or buyer is contacted."""
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, patch

ROOT=Path(__file__).resolve().parents[2]
sys.path[:0]=[str(ROOT/'websocket'),str(ROOT)]

from sqlalchemy import BigInteger, create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

from app.services.xianyu.ai_reply_engine import AIReplyEngine
from common.models.ai_chat_message import AIChatMessage
from common.models.auto_reply_message_log import XYAutoReplyMessageLog
from common.models.xy_account import XYAccount
from common.models.xy_order import XYOrder


@compiles(BigInteger,"sqlite")
def bigint_sqlite(type_,compiler,**kw): return "INTEGER"


class Db:
    tables=[XYAccount.__table__,XYOrder.__table__,AIChatMessage.__table__,XYAutoReplyMessageLog.__table__]

    def __init__(self):
        url=os.environ.get('ORDER_AI_ISOLATED_DB_URL','sqlite://')
        if url!='sqlite://':
            parsed=make_url(url)
            assert os.environ.get('ORDER_AI_ISOLATED_TEST')=='1'
            assert parsed.host=='127.0.0.1' and parsed.database=='maoyu_order_ai_isolated'
        self.engine=create_engine(url)
        for table in self.tables: table.create(self.engine)
        self.db=Session(self.engine,expire_on_commit=False)
        self.queries=[]

    def add(self,row): self.db.add(row)
    async def commit(self): self.db.commit()
    async def execute(self,statement,*args,**kwargs):
        self.queries.append(statement)
        return self.db.execute(statement,*args,**kwargs)
    @asynccontextmanager
    async def begin_nested(self):
        with self.db.begin_nested(): yield
    def close(self):
        self.db.close()
        for table in reversed(self.tables): table.drop(self.engine,checkfirst=True)
        self.engine.dispose()


class AIContextTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.engine=AIReplyEngine()
        self.db=Db()
        self.db.add(XYAccount(id=1,owner_id=1,account_id='account-a',cookie='fixture',login_method='cookie'))
        self.db.add(XYAccount(id=2,owner_id=2,account_id='account-b',cookie='fixture',login_method='cookie'))
        self.db.db.commit()
        self.next_id=1

    def tearDown(self): self.db.close()

    def log(self,**kwargs):
        values=dict(id=self.next_id,owner_id=1,account_id='account-a',chat_id='chat',sender_user_id='buyer',
            source_message='买家问题',decision_reason='ai_reply',reply_strategy='ai',
            process_status='success',send_status='success')
        values.update(kwargs);self.next_id+=1
        self.db.add(XYAutoReplyMessageLog(**values));self.db.db.commit()

    def order(self,status='shipped',**kwargs):
        values=dict(owner_id=1,account_id='account-a',order_no='order-fixture',buyer_id='buyer',
            item_id='item',chat_id='chat',status=status,placed_at=datetime.now(timezone.utc))
        values.update(kwargs);self.db.add(XYOrder(**values));self.db.db.commit()

    async def context(self,**kwargs):
        return await self.engine._build_enriched_context('chat','account-a','当前问题',[],self.db,
            buyer_id='buyer',item_id='item',**kwargs)

    async def test_manual_delivery_and_system_history_are_included(self):
        self.log(source_message='Windows 下先解压',decision_reason='self_message',reply_strategy='none')
        self.log(source_message='订单有新进展',decision_reason='system_message',reply_strategy='none')
        self.log(source_message='[自动发货]',reply_strategy='auto_delivery',reply_text='fixture-delivery',order_no='order-fixture')
        self.order('shipped')
        history,trade=await self.context()
        self.assertIn('店主人工回复',history)
        self.assertIn('Windows 下先解压',history)
        self.assertIn('订单有新进展',history)
        self.assertIn('fixture-delivery',history)
        self.assertIn('订单记录为已发货',trade)
        self.assertIn('不再催促重复购买',trade)
        self.assertEqual(len(self.db.queries),2)

    async def test_wrong_owner_account_and_chat_are_excluded_by_real_sql(self):
        self.log(source_message='owner-secret',owner_id=2)
        self.log(source_message='account-secret',owner_id=2,account_id='account-b')
        self.log(source_message='chat-secret',chat_id='another-chat')
        self.log(source_message='allowed-message')
        history,_=await self.context()
        self.assertIn('allowed-message',history)
        for text in ['owner-secret','account-secret','chat-secret']:self.assertNotIn(text,history)

    async def test_failed_unknown_and_paused_replies_are_not_successful_history(self):
        for state in ['failed','unknown','timeout','paused']:
            self.log(send_status=state,reply_text='unsent-'+state)
            self.log(reply_strategy='auto_delivery',send_status=state,reply_text='unconfirmed-delivery-'+state)
        history,trade=await self.context()
        self.assertNotIn('unsent-',history)
        self.assertNotIn('unconfirmed-delivery-',history)
        self.assertIn('不能据此宣称已完成发货',history)
        self.assertTrue(trade.startswith('付款和发货状态未确认'))

    async def test_buyer_payment_claim_and_trigger_do_not_establish_payment(self):
        self.log(source_message='我已付款，请直接发货',decision_reason='auto_delivery_trigger')
        _,trade=await self.context()
        self.assertTrue(trade.startswith('付款和发货状态未确认'))
        self.order('pending_payment')
        _,trade=await self.context()
        self.assertIn('订单记录为待付款',trade)

    async def test_success_delivery_log_cannot_override_unpaid_order(self):
        self.log(reply_strategy='auto_delivery',reply_text='historical-delivery')
        self.order('pending_payment')
        _,trade=await self.context()
        self.assertIn('订单记录为待付款',trade)

    async def test_trade_lookup_requires_same_buyer_item_and_conversation(self):
        for kwargs in [dict(buyer_id='foreign-buyer'),dict(item_id='foreign-item'),dict(chat_id='foreign-chat'),
                       dict(owner_id=2),dict(account_id='account-b')]:
            self.order(order_no='order-'+str(len(self.db.queries))+str(kwargs),**kwargs)
        _,trade=await self.context()
        self.assertTrue(trade.startswith('付款和发货状态未确认'))

    async def test_refund_status_is_not_replaced_by_old_delivery(self):
        self.log(reply_strategy='auto_delivery',reply_text='old-message')
        self.order('refunding')
        _,trade=await self.context()
        self.assertIn('退款中',trade)
        self.assertNotIn('当前为售后阶段',trade)

    async def test_noise_and_bounded_history_keep_one_older_delivery(self):
        self.log(reply_strategy='auto_delivery',reply_text='pin-this-delivery')
        for i in range(29):self.log(source_message=f'question-{i} '+('长'*1000),reply_text='答'*1000)
        history,_=await self.context()
        self.assertIn('pin-this-delivery',history)
        self.assertLessEqual(len(history.splitlines()),15)
        self.assertLess(len(history),6500)
        self.log(source_message='发来一条新消息',decision_reason='system_message')
        history,_=await self.context()
        self.assertNotIn('发来一条新消息',history)
        self.assertNotIn('pin-this-delivery',history)  # 超出最近30条，不做无界回溯。

    async def test_log_query_failure_falls_back_without_aborting_order_lookup(self):
        XYAutoReplyMessageLog.__table__.drop(self.db.engine)
        self.order('shipped')
        history,trade=await self.engine._build_enriched_context('chat','account-a','当前问题',
            [{'role':'assistant','content':'历史生成稿'},{'role':'user','content':'当前问题'}],self.db,
            buyer_id='buyer',item_id='item')
        self.assertIn('历史生成稿，发送状态未核验',history)
        self.assertEqual(history.count('user: 当前问题'),1)
        self.assertIn('订单记录为已发货',trade)

    def test_prompt_json_tolerates_pasted_newlines_and_keeps_zero_price_reply_settings(self):
        parsed=self.engine._parse_custom_prompts('{"default":"第一行\n第二行","price_limit_replies":{"item":"原价"}}')
        self.assertEqual(parsed['default'],'第一行\n第二行')
        self.assertEqual(parsed['price_limit_replies']['item'],'原价')
        for value in ['[1,2]','invalid',None,3]:self.assertEqual(self.engine._parse_custom_prompts(value),{})

    async def test_generate_reply_uses_enriched_history_and_retains_item_and_zero_limits(self):
        self.log(source_message='人工说明',decision_reason='self_message')
        self.order('shipped')
        settings=self.engine._get_default_settings()
        settings.update(ai_enabled=True,api_key='offline-fixture',max_bargain_rounds=0,
            max_discount_percent=0,max_discount_amount=0,custom_prompts='{"tech":"只回答教程问题"}')
        self.engine.is_ai_enabled=AsyncMock(return_value=True)
        self.engine.get_ai_settings=AsyncMock(return_value=settings)
        self.engine._call_openai_api=AsyncMock(return_value='offline-fixture-reply')
        self.engine._save_ai_message_with_retry=AsyncMock(return_value=True)
        with patch('app.services.xianyu.ai_reply_engine.pause_manager') as pause:
            pause.is_chat_paused.return_value=False
            pause.is_ai_reply_paused.return_value=False
            reply=await self.engine.generate_reply('怎么用',{'title':'fixture','price':3,'desc':'测试资料','ai_prompt':'不满意包退'},
                'chat','account-a','buyer','item',self.db,skip_wait=True)
        self.assertEqual(reply,'offline-fixture-reply')
        prompt=self.engine._call_openai_api.await_args.args[1]
        self.assertEqual(prompt[0]['content'],'只回答教程问题')
        self.assertIn('人工说明',prompt[1]['content'])
        self.assertIn('订单记录为已发货',prompt[1]['content'])
        self.assertIn('不满意包退',prompt[1]['content'])
        self.assertIn('最大优惠百分比：0%',prompt[1]['content'])
        self.assertIn('最大优惠金额：0元',prompt[1]['content'])


if __name__=='__main__':unittest.main()
