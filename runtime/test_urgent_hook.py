import json
from datetime import datetime, timezone
import unittest
import entrypoint as app
import test_entrypoint as fixtures


class UrgentEntryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.EntryTests(); self.fixture.setUp(); self.addCleanup(self.fixture.tearDown)
        self.fixture.config.update(enabled=True, targets_verified=True, bot_user_id='424242')
        self.fixture.worker.tick = lambda now, **kw: {'poll': 'ok', 'changes_sent': 2, 'weekly': 'not_ready'}
    def invoke_tick(self):
        results=[]
        self.fixture.module.run.side_effect=lambda worker,*args,**kwargs: results.append(worker.tick(datetime.now(timezone.utc)))
        code,out=self.fixture.invoke('--run',env={'GITHUB_READ_TOKEN':'fixture','DISCORD_BOT_TOKEN':'fixture'},discord_request=self.fixture.request)
        self.assertEqual(code,0,out);self.assertEqual(len(results),1)
        return results[0]
    def test_real_main_composes_disabled_alerts_and_keeps_normal_tick(self):
        result=self.invoke_tick();self.assertEqual(result['changes_sent'],2)
        self.assertEqual(result['urgent_alerts']['status'],'disabled')
        self.assertTrue(all(method=='GET' for method,_ in self.fixture.calls))
    def test_real_main_json_enable_without_producer_holds_everyone(self):
        self.fixture.config['urgent_alerts']={'enabled':True,'priority_field_id':'fixture-priority','urgent_option_id':'fixture-urgent'}
        result=self.invoke_tick();self.assertEqual(result['urgent_alerts']['reason'],'creation_source_unavailable')
        self.assertEqual(result['changes_sent'],2);self.assertTrue(all(method=='GET' for method,_ in self.fixture.calls))
    def transport(self,allow=True):
        value=app.PinnedDiscord('fake',None,allow,self.fixture.request);value.verify_identity();return value
    def payload(self,key):
        return {'content':'@everyone','allowed_mentions':{'parse':['everyone'],'users':[],'roles':[],'replied_user':False},
                'embeds':[{'footer':{'text':'Urgent · '+key[:16]}}],'nonce':key[:25],'enforce_nonce':True}
    def test_general_post_cannot_gain_everyone_even_when_alert_guard_bound(self):
        transport=self.transport();transport.bind_urgent_guard(lambda key:True);before=len(self.fixture.calls)
        with self.assertRaises(app.Blocked):transport('POST','/channels/'+app.CHANNEL+'/messages',self.payload('a'*64))
        self.assertEqual(len(self.fixture.calls),before)
    def test_special_post_needs_guard_and_readonly_mode_always_blocks(self):
        for allowed in (True,False):
            transport=self.transport(allowed);before=len(self.fixture.calls)
            with self.assertRaises(app.Blocked):transport.send_urgent_alert(self.payload('a'*64),'a'*64)
            self.assertEqual(len(self.fixture.calls),before)
            if not allowed:
                transport.bind_urgent_guard(lambda key:True)
                with self.assertRaises(app.Blocked):transport.send_urgent_alert(self.payload('a'*64),'a'*64)
    def test_special_post_rejects_borrowed_nonce_footer_or_mentions(self):
        transport=self.transport();transport.bind_urgent_guard(lambda key:True);before=len(self.fixture.calls)
        for kind in ('nonce','footer','mentions','content'):
            payload=self.payload('a'*64)
            if kind=='nonce':payload['nonce']='other'
            if kind=='footer':payload['embeds'][0]['footer']['text']='Urgent · other'
            if kind=='mentions':payload['allowed_mentions']['roles']=['unapproved']
            if kind=='content':payload['content']='@everyone @here'
            with self.assertRaises(app.Blocked):transport.send_urgent_alert(payload,'a'*64)
        self.assertEqual(len(self.fixture.calls),before)
    def test_only_owned_key_can_reach_exact_general_post(self):
        key='a'*64;transport=self.transport();transport.bind_urgent_guard(lambda candidate:candidate==key)
        with self.assertRaises(app.Blocked):transport.send_urgent_alert(self.payload('b'*64),'b'*64)
        before=len(self.fixture.calls);transport.send_urgent_alert(self.payload(key),key)
        self.assertEqual(self.fixture.calls[before:],[('POST','/channels/'+app.CHANNEL+'/messages')])
    def test_offline_entrypoint_declares_urgent_not_armed_without_credentials(self):
        self.fixture.config.update(enabled=False,targets_verified=False)
        code,out=self.fixture.invoke(env=fixtures.NoSecrets())
        self.assertEqual(code,0);self.assertFalse(json.loads(out)['urgent_alerts_armed'])


if __name__=='__main__':unittest.main()
