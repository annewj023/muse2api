"""Combined-release checks: queue API and mixed resource ordering."""
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
HOME=tempfile.TemporaryDirectory(prefix='m2a-release-integration-')
os.environ.update(MUSE2API_HOME=HOME.name,MUSE2API_PROFILE_ROOT=HOME.name,MUSE2API_KEY='fixture-only')
import app
from store import Store
from test_media_delete import Client


class ReleaseIntegrationTests(unittest.TestCase):
    def test_queue_put_preflight_is_allowed(self):
        async def check():
            async with Client(app.app,{}) as client:
                r=await client.request('OPTIONS','/admin/generation-queue',headers={
                    'origin':'https://example.invalid',
                    'access-control-request-method':'PUT',
                    'access-control-request-headers':'authorization,content-type'})
                self.assertEqual(r.status_code,200,r.body)
                r=await client.request('PUT','/admin/generation-queue',body=b'{"queue_timeout":60}',headers={'content-type':'application/json'})
                self.assertEqual(r.status_code,401)
        asyncio.run(check())

    def test_waiting_chat_does_not_reserve_a_media_account(self):
        store=Store(app.CFG);store.accounts=[];store.tasks={}
        account=store.add_account({'hatch_sess':'fixture'},'fixture')
        pool=app.AccountPoolManager(store);lock=app.ConcurrencyLock(1)
        waiting=threading.Event();errors=[]
        class TrackedLock:
            def acquire(self,*a,**kw):waiting.set();return lock.acquire(*a,**kw)
            def release(self):return lock.release()
            def __enter__(self):self.acquire();return self
            def __exit__(self,*a):self.release()
        def consume():
            try:list(app.safe_chat_stream(account['cookies'],'fixture',None,2,account['id']))
            except BaseException as ex:errors.append(ex)
        with patch.object(app,'store',store),patch.object(app,'ACCOUNT_POOL',pool),patch.object(app,'GEN_LOCK',TrackedLock()), \
             patch.object(app,'_renew_and_persist',return_value=None),patch.object(app,'_sync_cookies'), \
             patch.object(app.engine,'start'),patch.object(app.engine,'close_current_page'), \
             patch.object(app.engine,'chat_stream',return_value=iter(['ok'])):
            lock.acquire();thread=threading.Thread(target=consume,daemon=True);thread.start()
            leased=False
            try:
                self.assertTrue(waiting.wait(2),'chat did not reach slot acquisition')
                try:
                    pool.acquire(account_id=account['id'],timeout=.08);leased=True
                except app.MuseGenerationError:
                    pass
            finally:
                if leased:pool.release(account['id'])
                lock.release();thread.join(3)
            self.assertFalse(thread.is_alive())
            self.assertFalse(errors,errors)
            self.assertTrue(leased,'chat reserved an account while waiting for the media-held slot')
            self.assertFalse(lock.locked());self.assertFalse(pool.busy_accounts)

    def test_chat_cleanup_failure_releases_resources(self):
        store=Store(app.CFG);store.accounts=[];store.tasks={}
        account=store.add_account({'hatch_sess':'fixture'},'fixture')
        pool=app.AccountPoolManager(store);lock=app.ConcurrencyLock(1)
        with patch.object(app,'store',store),patch.object(app,'ACCOUNT_POOL',pool),patch.object(app,'GEN_LOCK',lock), \
             patch.object(app,'_renew_and_persist',return_value=None),patch.object(app,'_sync_cookies'), \
             patch.object(app.engine,'start'),patch.object(app.engine,'close_current_page',side_effect=RuntimeError('fixture cleanup')), \
             patch.object(app.engine,'chat_stream',return_value=iter(['ok'])):
            self.assertEqual(list(app.safe_chat_stream(account['cookies'],'fixture',None,2,account['id'])),['ok'])
            self.assertFalse(lock.locked());self.assertFalse(pool.busy_accounts)

if __name__=='__main__':
    unittest.main(verbosity=2)
