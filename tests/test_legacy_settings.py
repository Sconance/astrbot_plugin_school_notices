import copy,importlib.util,json,unittest
from pathlib import Path
P=Path(__file__).resolve().parents[1]
from tests.support import load_plugin
m = load_plugin()

class SettingsTests(unittest.TestCase):
    def test_upgrade_preserves_behavior(self):
        for seconds in [60,90,180,300,3600,7200]:
            rule={'id':'stable','name':'通知','url':'https://school.test/list.htm','targets':['bot:GroupMessage:123'],'keywords':['报名'],'exclude':['撤销'],'source':'学院','message_template':'{source}: {title} {url}','advanced':{'selector':'#notices a','complete_metadata':False}}
            config={'interval_seconds':seconds,'subscriptions':[rule]}
            before=copy.deepcopy(rule);key=m.SchoolNotices.source_key(rule);article={'title':'报名通知','url':'https://school.test/info/1/1.htm'};message=m.render_notice(rule,article)
            m.migrate_settings_layout(config)
            self.assertEqual(m.configured_interval(config),seconds)
            self.assertEqual(m.SchoolNotices.source_key(rule),key)
            self.assertEqual(m.render_notice(rule,article),message)
            for k,v in before.items():self.assertEqual(rule[k],v)
            self.assertTrue(rule['show_more'])
    def test_user_choices_are_not_reset(self):
        c={'_settings_version':1,'interval_preset':'自定义','interval_seconds':75,'show_advanced':True,'subscriptions':[{'show_more':False,'exclude':['报名']}]}
        before=copy.deepcopy(c);m.migrate_settings_layout(c);self.assertEqual(c,before);self.assertEqual(m.configured_interval(c),75)
        c['interval_preset']='每5分钟';self.assertEqual(m.configured_interval(c),300)
    def test_default_layout_and_seconds_validation(self):
        c={'subscriptions':[{'name':'通知','source':'通知'}]};m.migrate_settings_layout(c)
        self.assertEqual(c['interval_preset'],'每3分钟');self.assertFalse(c['subscriptions'][0]['show_more'])
        self.assertEqual(m.configured_interval({'interval_seconds':'bad'}),180)
        self.assertEqual(m.configured_interval({'interval_preset':'自定义','interval_seconds':20}),60)
    def test_disclosure_and_hidden_keys(self):
        schema=json.loads((P/'_conf_schema.json').read_text('utf-8'));items=schema['subscriptions']['templates']['column']['items']
        for k in ['exclude','source','message_template','advanced']:self.assertEqual(items[k]['condition'],{'show_more':True})
        self.assertEqual(schema['interval_seconds']['condition'],{'interval_preset':'自定义'})
        self.assertTrue(items['id']['invisible']);self.assertFalse(items['targets']['show_key'])

if __name__=='__main__':unittest.main(verbosity=2)
