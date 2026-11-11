import unittest
from acma.p2_wiki_policy import WikiBrowsePolicy


class WikiPolicyTests(unittest.TestCase):
    def test_article_navigation_and_find_without_web_forms(self):
        import time
        p=WikiBrowsePolicy('奇麒麟');p.windows[(1,2)]='article';p.activated=(1,2)
        p.activation_time=time.monotonic();p.navigation_submitted=True;p.article_clicked=True
        for key in ('f','home','end'):
            p.validate('press_key',{'pid':1,'window_id':2,'key':key,'modifiers':['ctrl']})
        p.find_requested=True
        with self.assertRaises(ValueError):p.validate('type_text',{'pid':1,'window_id':2,'text':'获得方式'})
        p.elements[(1,2)]={'f':{'role':'Edit','label':'在页面上查找','in_web_content':False}}
        p.validate('type_text',{'pid':1,'window_id':2,'text':'获得方式'})
        with self.assertRaises(ValueError):p.validate('type_text',{'pid':1,'window_id':2,'text':'arbitrary form text'})

    def test_only_first_encyclopedia_link(self):
        p=WikiBrowsePolicy('奇麒麟');p.windows[(1,2)]='search';p.activated=(1,2)
        import time
        p.activation_time=time.monotonic();p.navigation_submitted=True
        p.accept('get_window_state',{'pid':1,'window_id':2},{'elements':[
            {'role':'Hyperlink','label':'奇麒麟 神奇宝贝百科','element_token':'a','enabled':True},
            {'role':'Hyperlink','label':'奇麒麟 宝可梦百科 other','element_token':'b','enabled':True}]})
        p.validate('click',{'pid':1,'window_id':2,'element_token':'a'})
        with self.assertRaises(ValueError):p.validate('click',{'pid':1,'window_id':2,'element_token':'b'})
        with self.assertRaises(ValueError):p.validate('press_key',{'pid':1,'window_id':2,'key':'enter','modifiers':[]})

    def test_final_requires_article_click_url_and_visible_heading(self):
        p=WikiBrowsePolicy('奇麒麟')
        state={'window_bounds':{'x':0,'y':0,'width':1024,'height':728},'elements':[
            {'role':'Document','value':'https://wiki.52poke.com/wiki/奇麒麟'},
            {'role':'Text','label':'获得方式','frame':{'x':20,'y':400,'w':100,'h':30}}]}
        self.assertFalse(p.verified(state));p.article_clicked=True
        self.assertTrue(p.verified(state))
        state['elements'][1]['frame']['y']=900
        self.assertFalse(p.verified(state))
