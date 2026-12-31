import concurrent.futures
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stderr
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar
from unittest.mock import patch

import agent
import web


class Fake(BaseHTTPRequestHandler):
    posts: ClassVar[list] = []
    status = 201
    def log_message(self, *args): pass
    def do_GET(self):
        if self.path == "/unavailable":
            self.send_response(503, "SYNTHETIC_PRIVATE_REMOTE_REASON"); self.end_headers(); return
        if self.path == "/invalid-json":
            self.send_response(200); self.end_headers(); self.wfile.write(b"{invalid"); return
        data = json.dumps({'hits':[{'title':'A useful item','url':'https://example.com/item','points':5},{'title':'Another item','url':'https://example.com/other'}]}).encode()
        self.send_response(200); self.end_headers(); self.wfile.write(data)
    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.posts.append(data)
        self.send_response(self.status); self.end_headers()
        self.wfile.write(json.dumps({'html_url':'https://github.com/a/b/issues/1','number':1}).encode())

def serve(handler):
    server = ThreadingHTTPServer(('127.0.0.1',0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server

class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.server = serve(Fake)
        self.desk = serve(web.Desk)
        self.public = serve(web.Public)
        self.addCleanup(self.tmp.cleanup)
        for server in (self.server,self.desk,self.public):
            self.addCleanup(server.server_close); self.addCleanup(server.shutdown)
        Fake.posts = []; Fake.status = 201
        self.url = 'http://127.0.0.1:' + str(self.server.server_port)
        self.cfg = root / 'config.json'
        self.cfg.write_text(json.dumps({'about_me':'Developer','sources':[{'name':'News','kind':'hn','url':self.url}],'code_repo':'a/b','inbox_repo':'a/c','model':'sonnet','forest':{'seed':7,'wind':'E','gestures':[{'tick':0,'ignite':[6,10]}],'wish':'Save trees'}}))
        self.log = root / 'prompt'
        self.model = root / 'model.py'
        self.model.write_text('import sys,json,os\nprompt=sys.stdin.read()\nopen(os.environ["TEST_PROMPT"],"w").write(prompt)\nprint(json.dumps({"structured_output":json.loads(os.environ["TEST_OUTPUT"]) if "TEST_OUTPUT" in os.environ else {"pick":int(os.environ.get("TEST_PICK","0")),"why":"For you.","issue_title":"Try @someone repo/name#12","issue_body":"See https://github.com/a/b"}}))\n')
        self.env = patch.dict(os.environ, {'YES_OR_NO_DB':str(root/'db'), 'YES_OR_NO_GATEWAY':self.url, 'YES_OR_NO_MODEL_CMD':'python3 '+str(self.model), 'TEST_PROMPT':str(self.log)})
        self.env.start(); self.addCleanup(self.env.stop)
        self.config = patch.object(agent, 'CONFIG', self.cfg); self.config.start(); self.addCleanup(self.config.stop)
        agent.init()

    def req(self, server, path, body=None, headers=None, method=None):
        url = f'http://127.0.0.1:{server.server_port}{path}'
        req = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(), headers=headers or {}, method=method)
        try:
            with urllib.request.urlopen(req) as r: return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e: return e.code, json.loads(e.read())

    def headers(self): return {'Origin':f'http://127.0.0.1:{self.desk.server_port}','Content-Type':'application/json'}
    def decision(self, draft, choice='yes', comment=''):
        return {'id':draft['id'],'choice':choice,'issue_title':draft['issue_title'],'issue_body':draft['issue_body'],'comment':comment}

    def test_quiet(self):
        value = '@someone owner/repo#12 https://github.com/x/y'
        result = '@\u200bsomeone owner/repo#\u200b12 https://redirect.github.com/x/y'
        self.assertEqual(agent.quiet(value), result)
        self.assertEqual(agent.quiet(result), result)

    def test_journey_and_exact_post(self):
        agent.look(); draft = agent.state(True)['waiting']
        status, state = self.req(self.desk,'/decide',self.decision(draft),self.headers())
        self.assertEqual(status,200)
        self.assertEqual(Fake.posts,[{'title':draft['issue_title'],'body':draft['issue_body']}])
        self.assertEqual(state['history'][0]['choice'],'yes')
        self.assertEqual(state['history'][0]['result_url'],'https://github.com/a/b/issues/1')

    def test_no_and_feedback(self):
        agent.look(); draft=agent.state(True)['waiting']
        self.assertEqual(self.req(self.desk,'/decide',self.decision(draft,'no','too theoretical'),self.headers())[0],200)
        agent.look()
        self.assertIn('too theoretical',self.log.read_text())
        self.assertEqual(Fake.posts,[])

    def test_concurrent_yes(self):
        agent.look(); draft=agent.state(True)['waiting']; decision=self.decision(draft)
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            statuses=list(pool.map(lambda _:self.req(self.desk,'/decide',decision,self.headers())[0],range(2)))
        self.assertEqual(sorted(statuses),[200,409]); self.assertEqual(len(Fake.posts),1)

    def test_finds_the_connector_as_sprites_lists_it(self):
        listed={'connections':[{'provider':'custom_api','provider_account_name':'other','gateway_base_url':'http://gw/other'},
                               {'provider':'custom_api','provider_account_name':'yes-or-no-github','gateway_base_url':'http://gw/mine'}]}
        with patch.dict(os.environ), patch.object(agent,'request',return_value=(200,json.dumps(listed))):
            os.environ.pop('YES_OR_NO_GATEWAY',None)
            self.assertEqual(agent.gateway(),'http://gw/mine')

    def test_gateway_refusal(self):
        agent.look(); Fake.status=403
        status, _ = self.req(self.desk,'/decide',self.decision(agent.state(True)['waiting']),self.headers())
        self.assertEqual(status,502); self.assertIn('refused', agent.state(True)['waiting']['error'])

    def test_errors_say_whether_an_issue_may_exist(self):
        agent.look(); Fake.status=502
        self.req(self.desk,'/decide',self.decision(agent.state(True)['waiting']),self.headers())
        self.assertEqual(agent.state(True)['waiting']['error'], agent.UNCERTAIN)
        with patch.dict(os.environ, {'YES_OR_NO_GATEWAY':''}), patch.object(agent, 'request', side_effect=OSError):
            self.req(self.desk,'/decide',self.decision(agent.state(True)['waiting']),self.headers())
        self.assertIn('Nothing was sent', agent.state(True)['waiting']['error'])

    def test_look_logs_failed_sources_without_leaking_details(self):
        cfg = json.loads(self.cfg.read_text())
        cfg['sources'] += [
            {'name':'Unsupported', 'kind':'rss', 'url':self.url},
            {'name':'Bad XML', 'kind':'atom', 'url':self.url},
            {'name':'Bad JSON', 'kind':'hn', 'url':self.url+'/invalid-json'},
            {'name':'Unavailable', 'kind':'hn', 'url':self.url+'/unavailable'},
            {'name':'Bad\nURL', 'kind':'hn', 'url':'invalid://user:SYNTHETIC_PRIVATE_TOKEN@localhost/feed'},
            {'name':'No scheme', 'kind':'hn', 'url':'SYNTHETIC_PRIVATE_TOKEN@localhost/feed'},
        ]
        self.cfg.write_text(json.dumps(cfg))
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            agent.look()
        self.assertEqual(stderr.getvalue().splitlines(), [
            'Source "Unsupported" failed: Unknown source kind',
            'Source "Bad XML" failed: Invalid XML',
            'Source "Bad JSON" failed: Invalid JSON',
            'Source "Unavailable" failed: HTTP error 503',
            'Source "Bad\\nURL" failed: Network request failed (unknown url type)',
            'Source "No scheme" failed: Network request failed (unknown url type)',
        ])
        private = agent.state(True)
        self.assertIsNone(private['last_look']['error'])
        self.assertEqual(private['waiting']['source'], 'News')
        _, public = self.req(self.public, '/state.json')
        self.assertEqual(public['last_look']['sources'], [{'name':s['name'], 'count':2 if i == 0 else None} for i,s in enumerate(cfg['sources'])])
        self.assertNotIn('error', public['last_look'])
        self.assertNotIn('SYNTHETIC_PRIVATE', json.dumps(public))

    def test_all_sources_failed_still_reports_existing_error(self):
        stderr = io.StringIO()
        with (
            patch.object(agent, 'source_items', side_effect=urllib.error.URLError('SYNTHETIC_PRIVATE_URL')),
            redirect_stderr(stderr),
            self.assertRaisesRegex(ValueError, 'All sources failed'),
        ):
            agent.look()
        self.assertEqual(stderr.getvalue(), 'Source "News" failed: Network request failed\n')
        self.assertFalse(self.log.exists())
        private = agent.state(True)
        self.assertIsNone(private['waiting'])
        self.assertEqual(private['last_look']['error'], 'All sources failed.')
        self.assertEqual(private['last_look']['sources'], [{'name':'News','count':None}])

    def test_model_failure_is_readable(self):
        with patch.dict(os.environ, {'YES_OR_NO_MODEL_CMD':'false'}), self.assertRaises(ValueError):
            agent.look()
        self.assertIn('signed in', agent.state(True)['last_look']['error'])

    def test_public_and_desk_guards(self):
        agent.look(); draft=agent.state(True)['waiting']
        agent.decide(**self.decision(draft,'no','secret comment'))
        self.assertEqual(self.req(self.public,'/state.json',{},method='POST')[0],405)
        self.assertEqual(self.req(self.public,'/static/desk.html')[0],404)
        self.assertEqual(self.req(self.public,'/static/../desk.html')[0],404)
        _, state=self.req(self.public,'/state.json')
        self.assertNotIn('secret comment',json.dumps(state)); self.assertNotIn('error',json.dumps(state))
        self.assertEqual(self.req(self.desk,'/look',{}, {'Content-Type':'application/json'})[0],403)
        self.assertEqual(self.req(self.desk,'/look',{}, {'Origin':'http://foreign','Content-Type':'application/json'})[0],403)
        self.assertEqual(self.req(self.desk,'/state.json',headers={'x-sprite-public-internet':'true'})[0],403)

    def test_public_pages_and_recorded_run(self):
        base = f'http://127.0.0.1:{self.public.server_port}'
        def get(path):
            with urllib.request.urlopen(base+path) as r: return r.headers['Content-Type'], r.read().decode()
        # the replay needs neither the model nor the database
        with patch.object(agent,'connect',side_effect=AssertionError('database opened')), patch.object(agent,'ask_model',side_effect=AssertionError('model called')):
            self.assertIn('/static/worlds.js', get('/')[1])
            self.assertIn('/static/gate.js', get('/morning')[1])
            kind, body = get('/world.json')
        self.assertEqual(kind,'application/json')
        self.assertEqual(json.loads(body), json.loads((Path(__file__).parent/'docs/example-world.json').read_text()))
        self.assertEqual(self.req(self.public,'/world.json',{},method='POST')[0],405)
        self.assertEqual(self.req(self.desk,'/world.json')[0],404)

    def test_waiting_prevents_second_model(self):
        agent.look(); self.log.unlink()
        self.assertEqual(self.req(self.desk,'/look',{},self.headers())[0],409)
        self.assertFalse(self.log.exists())

    def test_invalid_selection(self):
        with patch.dict(os.environ, {'TEST_PICK':'999'}), self.assertRaises(ValueError):
            agent.look()
        state=agent.state(True)
        self.assertIsNone(state['waiting']); self.assertIsNotNone(state['last_look']['error'])

    def test_fork_and_replay(self):
        import worlds
        output = {'x0':12,'y0':0,'x1':12,'y1':21,'why':'A break.'}
        with patch.dict(os.environ, {'TEST_OUTPUT':json.dumps(output)}), patch.object(agent, 'gateway', side_effect=AssertionError('gateway called')), patch.object(agent, 'connect', side_effect=AssertionError('database opened')), patch.object(agent.subprocess, 'run', wraps=subprocess.run) as model:
            path = agent.fork()
        self.assertEqual(model.call_count, 1)
        record = json.loads(path.read_text())
        self.assertEqual(list(path.parent.glob('*.json')), [path])
        self.assertEqual(worlds.replay(record), worlds.compare(7,'E',[{'tick':0,'ignite':[6,10]}],record['cut']))
        self.assertEqual(Fake.posts, [])
        self.assertIsNone(agent.state(True)['waiting'])
        self.assertEqual(json.loads(self.log.read_text())['map'], worlds.forest(7))
        record['worlds']['whole']['burned'] += 1
        with self.assertRaises(ValueError): worlds.replay(record)

    def test_fork_cli_and_replay_cli(self):
        root = Path(self.tmp.name)
        output = {'x0':12,'y0':0,'x1':12,'y1':21,'why':'A break.'}
        env = dict(os.environ, YES_OR_NO_DB=str(root/'fresh'/'db'), TEST_OUTPUT=json.dumps(output))
        app = Path(agent.__file__).parent
        fork = subprocess.run([sys.executable,str(app/'agent.py'),'fork'], env=env, text=True, capture_output=True, check=False)
        self.assertEqual(fork.returncode, 0, fork.stderr)
        path = Path(fork.stdout.splitlines()[-1])
        self.assertFalse((root/'fresh'/'db').exists())
        replay = subprocess.run([sys.executable,str(app/'worlds.py'),'replay',str(path)], text=True, capture_output=True, check=False)
        self.assertEqual(replay.returncode, 0, replay.stderr)
        self.assertIn('whole 495 0 326 169', replay.stdout)
        self.assertIn('Replay matches.', replay.stdout)
        record = json.loads(path.read_text()); record['rule'] = 2; path.write_text(json.dumps(record))
        replay = subprocess.run([sys.executable,str(app/'worlds.py'),'replay',str(path)], text=True, capture_output=True, check=False)
        self.assertEqual(replay.returncode, 1)
        self.assertIn('rule', replay.stderr)

    def test_fork_invalid_scenario_does_not_call_model(self):
        import worlds
        cfg = json.loads(self.cfg.read_text())
        original = cfg['forest']
        cut = {'x0':12,'y0':0,'x1':12,'y1':21}
        output = dict(cut, why='A break.')
        cases = [
            ({'seed':'7'}, 'Invalid seed.'),
            ({'wind':'NE'}, 'Invalid wind.'),
            ({'gestures':[]}, 'Invalid gestures.'),
            ({'gestures':[{'tick':-1,'ignite':[6,10]}]}, 'Invalid gesture.'),
            ({'gestures':[{'tick':0,'ignite':[6]}]}, 'Invalid ignition.'),
            ({'gestures':[{'tick':0,'ignite':[-1,10]}]}, 'Ignition must be on a tree.'),
            ({'gestures':[{'tick':0,'ignite':[7,16]}]}, 'Ignition must be on a tree.'),
        ]
        for change, message in cases:
            with self.subTest(change=change):
                self.log.unlink(missing_ok=True)
                scenario = dict(original, **change)
                cfg['forest'] = scenario
                self.cfg.write_text(json.dumps(cfg))
                with self.assertRaises(ValueError) as compared:
                    worlds.compare(scenario['seed'], scenario['wind'], scenario['gestures'], cut)
                self.assertEqual(str(compared.exception), message)
                with patch.dict(os.environ, {'TEST_OUTPUT':json.dumps(output)}), self.assertRaises(ValueError) as forked:
                    agent.fork()
                self.assertEqual(str(forked.exception), message)
                self.assertFalse(self.log.exists(), 'The fake model was called')
                self.assertFalse((Path(self.tmp.name)/'worlds').exists())
                self.assertEqual(Fake.posts, [])
                self.assertIsNone(agent.state(True)['waiting'])

    def test_fork_invalid_cut_saves_nothing(self):
        output = {'x0':6,'y0':10,'x1':6,'y1':10,'why':'Bad break.'}
        with patch.dict(os.environ, {'TEST_OUTPUT':json.dumps(output)}), self.assertRaises(ValueError):
            agent.fork()
        self.assertFalse((Path(self.tmp.name)/'worlds').exists())
        self.assertEqual(Fake.posts, [])
        self.assertIsNone(agent.state(True)['waiting'])

class ConnectionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {'YES_OR_NO_DB':str(Path(tmp.name)/'db')})
        env.start(); self.addCleanup(env.stop)
        agent.init()

    def assert_closed(self, db):
        with self.assertRaises(sqlite3.ProgrammingError):
            db.execute('SELECT 1')

    def test_connect_commits_and_closes(self):
        with agent.connect() as db:
            db.execute('INSERT INTO looks (at) VALUES (?)', ('test',))
        # A separate connection must see the committed row.
        with agent.connect(readonly=True) as reader:
            self.assertEqual(reader.execute('SELECT at FROM looks').fetchone()['at'], 'test')
        self.assert_closed(db)
        self.assert_closed(reader)

    def test_connect_rolls_back_and_closes(self):
        with self.assertRaisesRegex(RuntimeError, 'abort'), agent.connect() as db:
            db.execute('INSERT INTO looks (at) VALUES (?)', ('test',))
            raise RuntimeError('abort')
        with agent.connect(readonly=True) as reader:
            self.assertEqual(reader.execute('SELECT COUNT(*) FROM looks').fetchone()[0], 0)
        self.assert_closed(db)

    def test_readonly_connect_rejects_writes_and_closes(self):
        with self.assertRaises(sqlite3.OperationalError), agent.connect(readonly=True) as db:
            db.execute('INSERT INTO looks (at) VALUES (?)', ('test',))
        self.assert_closed(db)

class WorldsTests(unittest.TestCase):
    def test_determinism_and_divergence(self):
        import worlds
        gestures = [{'tick':0,'ignite':[6,10]}]
        cut = {'x0':12,'y0':0,'x1':12,'y1':21}
        record = worlds.compare(7,'E',gestures,cut)
        self.assertEqual(record, worlds.compare(7,'E',gestures,cut))
        whole, other = record['worlds']['whole'], record['worlds']['cut']
        self.assertEqual((whole['trees'], whole['burned'], whole['standing']), (495,326,169))
        self.assertGreaterEqual(whole['burned'], whole['trees'] * .4)
        self.assertNotEqual(whole['burned'], other['burned'])
        self.assertLessEqual(set().union(*other['fire']), set().union(*whole['fire']))
        self.assertEqual(other['standing'], other['trees']-other['cut']-other['burned'])

    def test_committed_example_still_replays(self):
        import worlds
        record = json.loads((Path(__file__).parent/'docs/example-world.json').read_text())
        result = worlds.replay(record)
        self.assertGreater(result['worlds']['cut']['standing'], result['worlds']['whole']['standing'])

    @unittest.skipUnless(shutil.which('node'), 'needs node')
    def test_page_shows_the_recorded_figures(self):
        root = Path(__file__).parent
        script = (root/'static/worlds.js').read_text().split('/* ---------- pixel art')[0] + '''
        const record = JSON.parse(require('fs').readFileSync(0)), {cut, whole} = record.worlds;
        const last = Math.max(cut.fire.length, whole.fire.length) - 1;
        const forest = makeForest(7), at = snap(forest, 6, 10, SANDBOX_CUT);
        const run = (c) => simulate(forest, 7, at, c), a = run(SANDBOX_CUT), b = run(null);
        console.log(JSON.stringify({
          cut: countsAt(cut, last), whole: countsAt(whole, last), early: burning(whole, 0),
          yes: sentence(record, last, 'yes', false), no: sentence(record, last, 'no', false),
          same: JSON.stringify(run(null)) === JSON.stringify(b),
          subset: a.fire.flat().every((i) => b.fire.flat().includes(i)),
          counts: [a, b].every((w) => countsAt(w, w.fire.length).standing === w.standing),
        }));'''
        run = subprocess.run(['node','-e',script], input=(root/'docs/example-world.json').read_text(), text=True, capture_output=True, check=False)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout), {
            'cut':{'standing':488,'burned':4,'cut':3}, 'whole':{'standing':169,'burned':326,'cut':0}, 'early':True,
            'yes':'Good call. Cutting kept 319 more trees standing: 488 against 169.',
            'no':'Costly call. Cutting kept 319 more trees standing: 488 against 169.',
            'same':True, 'subset':True, 'counts':True})

    def test_invalid_inputs(self):
        import worlds
        gestures = [{'tick':0,'ignite':[6,10]}]
        valid = {'x0':12,'y0':0,'x1':12,'y1':21}
        for cut in ({'x0':1,'y0':1,'x1':3,'y1':3}, {'x0':-1,'y0':0,'x1':0,'y1':1}, {'x0':True,'y0':0,'x1':1,'y1':1}, {'x0':6,'y0':10,'x1':6,'y1':10}):
            with self.subTest(cut=cut), self.assertRaises(ValueError): worlds.compare(7,'E',gestures,cut)
        for bad in ([], [{'tick':True,'ignite':[6,10]}], [{'tick':0,'ignite':[True,10]}], [{'tick':501,'ignite':[6,10]}], [{'tick':0,'ignite':[30,10]}]):
            with self.subTest(gestures=bad), self.assertRaises(ValueError): worlds.compare(7,'E',bad,valid)

if __name__ == '__main__': unittest.main()
