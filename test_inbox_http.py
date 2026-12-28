"""Real local entry-point coverage for inbox/project isolation and safe rendering."""
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from dashboard import ROOT, make_server
from tools.prepare_inbox import prepare


class InboxHTTPTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.config=prepare(Path(self.tmp.name)/'fixture',observations=True)
        self.default_data=Path(self.tmp.name)/'must-not-be-created'
        self.server=None
    def start(self,enabled=False):
        if enabled:
            c=json.loads(self.config.read_text());c['projects'][0]['local_operations']=True;self.config.write_text(json.dumps(c))
        self.server=make_server(self.default_data,port=0,inbox_config=self.config)
        t=threading.Thread(target=self.server.serve_forever,daemon=True);t.start()
        self.addCleanup(self.stop);self.base='http://127.0.0.1:'+str(self.server.server_port)
    def stop(self):
        if self.server:self.server.shutdown();self.server.server_close();self.server=None
    def request(self,path,body=None,headers=None):
        h=headers or {}
        if body is not None:h=dict({'Content-Type':'application/json','Origin':self.base},**h)
        req=Request(self.base+path,data=json.dumps(body).encode() if body is not None else None,headers=h)
        try:
            with urlopen(req) as r:return r.status,r.headers,r.read()
        except HTTPError as r:
            with r:return r.code,r.headers,r.read()
    def journals(self):return {str(p):p.read_bytes() for p in self.config.parent.rglob('events.jsonl')}
    def test_actual_inbox_route_read_only_and_scoped_project_get(self):
        before=self.journals();self.start()
        code,headers,page=self.request('/');self.assertEqual(200,code);self.assertEqual((ROOT/'web/inbox.html').read_bytes(),page)
        self.assertIn("base-uri 'none'",headers['Content-Security-Policy']);self.assertEqual('no-referrer',headers['Referrer-Policy'])
        code,_,raw=self.request('/api/inbox');self.assertEqual(200,code);state=json.loads(raw)
        self.assertEqual([6,3,1],[len(state[lane]) for lane in ('today','watch','held')])
        self.assertNotIn('journal_dir',raw.decode())
        code,_,page=self.request('/project/field-guide');self.assertEqual(200,code);self.assertEqual((ROOT/'web/project.html').read_bytes(),page)
        code,_,raw=self.request('/api/state?project=field-guide');self.assertEqual(200,code);selected=json.loads(raw)
        self.assertEqual('field-guide',selected['project']['id']);self.assertFalse(selected['local_operations']);self.assertTrue(selected['inbox_context'])
        self.assertFalse(self.default_data.exists());self.assertEqual(before,self.journals())
    def test_readonly_post_wrong_targets_and_cross_origin_do_not_write(self):
        before=self.journals();self.start()
        command=dict(action='restart',payload={},expected_version=2)
        for path,status in [('/api/action?project=field-guide',403),('/api/action?project=not-configured',404),('/api/action?project=../../other',404),('/api/action',404),('/api/inbox',404)]:
            with self.subTest(path=path):self.assertEqual(status,self.request(path,command)[0])
        self.assertEqual(404,self.request('/project/not-configured')[0]);self.assertEqual(404,self.request('/api/state?path=unconfigured-fixture')[0])
        self.assertEqual(403,self.request('/api/inbox',headers={'Origin':'https://other.example.test'})[0])
        self.assertEqual(403,self.request('/api/inbox',headers={'Host':'other.example.test'})[0])
        self.assertEqual(before,self.journals());self.assertFalse(self.default_data.exists())
    def test_explicitly_enabled_existing_local_operation_stays_in_selected_project(self):
        self.start(enabled=True);before=self.journals()
        code,_,raw=self.request('/api/state?project=field-guide');s=json.loads(raw);self.assertTrue(s['local_operations'])
        command=dict(action='restart',expected_version=s['version'],payload={})
        code,_,raw=self.request('/api/action?project=field-guide',command);self.assertEqual(200,code)
        after=json.loads(raw)['state'];self.assertEqual('field-guide',after['project']['id']);self.assertEqual(s['version']+1,after['version']);self.assertTrue(after['local_operations'])
        changed=[name for name,value in before.items() if self.journals()[name]!=value];self.assertEqual(1,len(changed));self.assertIn('/field-guide/',changed[0])
        self.assertEqual(403,self.request('/api/action?project=volunteer-handout',command)[0])
        self.assertEqual(409,self.request('/api/action?project=field-guide',command)[0])
    def test_cli_inspect_and_inbox_apply_rejection(self):
        self.start();before=self.journals();expected=json.loads(self.request('/api/inbox')[2])
        p=subprocess.run([sys.executable,'-B',str(ROOT/'dashboard.py'),'--inbox',str(self.config),'--inspect'],capture_output=True,text=True)
        self.assertEqual(0,p.returncode,p.stderr);self.assertEqual(expected,json.loads(p.stdout))
        request=Path(self.tmp.name)/'command.json';request.write_text(json.dumps(dict(action='restart',payload={},expected_version=2)))
        p=subprocess.run([sys.executable,'-B',str(ROOT/'dashboard.py'),'--inbox',str(self.config),'--apply',str(request)],capture_output=True,text=True)
        self.assertNotEqual(0,p.returncode);self.assertIn('read-only',p.stderr);self.assertEqual(before,self.journals())


if __name__=='__main__':unittest.main()
