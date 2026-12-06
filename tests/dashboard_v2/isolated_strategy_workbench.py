"""Run the candidate dashboard with the Windows native worker and two captured exchanges."""
from contextlib import ExitStack
from io import BytesIO
from pathlib import Path
from secrets import compare_digest, token_hex
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit
import json
import os
import sys

from experiments.dashboard_v2 import m4_runtime
from experiments.dashboard_v2.operations_api import Operations
from experiments.dashboard_v2.windows_workspace_host import WindowsHost
from tests.openai_arbitrage.test_strategy_lifecycle import StrategyLifecycleTests


def request(server,path,headers,body=None,*,as_response=False):
    """Exercise the HTTP handler directly, including the owner and local-origin checks."""
    data=json.dumps(body).encode() if body is not None else b''
    port=server.server_port
    method='POST' if body is not None else 'GET'
    fields=dict(headers,Host=f'127.0.0.1:{port}',Origin=f'http://127.0.0.1:{port}')
    if body is not None:
        fields.update({'Content-Length':str(len(data)),'Content-Type':'application/json'})
    raw=(f'{method} {path} HTTP/1.0\r\n'+''.join(f'{k}: {v}\r\n' for k,v in fields.items())+'\r\n').encode()+data
    answer=BytesIO()
    connection=SimpleNamespace(makefile=lambda *_:BytesIO(raw),sendall=answer.write,settimeout=lambda _:None)
    server.RequestHandlerClass(connection,('127.0.0.1',12345),server)
    head,body=answer.getvalue().split(b'\r\n\r\n',1)
    for line in head.decode('latin1').splitlines()[1:]:
        if line.lower().startswith('set-cookie:'):
            headers['Cookie']=line.split(':',1)[1].strip().split(';',1)[0]
    if as_response:
        return int(head.splitlines()[0].split()[1]),body
    if head.splitlines()[0].split()[1] not in (b'200',b'202'):
        raise RuntimeError((path,head.splitlines()[0],body[:140]))
    return body


def workbench(verify=False,views=None,exercise=None):
    case=StrategyLifecycleTests()
    with ExitStack() as stack:
        stack.callback(case.doCleanups)
        print('正在准备隔离账户、独立账本和模拟交易所…',flush=True)
        scene=stack.enter_context(case.setup_service(resting=True))
        driver,spec,decision,engine,balance=case.scenario(scene)
        directory=scene.directory.parent/'isolated-dashboard'
        ops=Operations(directory)
        host=WindowsHost(scene.package,scene.service,directory,'6'*64)
        stack.callback(host.group_ledger.close)
        entry=token_hex(32)
        owner=lambda auth:isinstance(auth,str) and compare_digest(auth,'Bearer '+entry)
        host._workspace_owner_access=host._owner_control_access=owner
        original_frontend=host.frontend
        def labeled_frontend(revision):
            bundle=original_frontend(revision)
            tag=b'<body data-local-workbench>'
            assert tag in bundle['index.html']
            bundle['index.html']=bundle['index.html'].replace(tag,tag+'<div class="isolated-caption">隔离验收 · 模拟账户与交易所</div>'.encode(),1)
            bundle['strategies.css']+=b'\n.isolated-caption{position:fixed;z-index:60;bottom:0;left:0;padding:4px 10px;background:#49350e;color:#ffe6a3;font:600 12px system-ui;pointer-events:none}'
            return bundle
        host.frontend=labeled_frontend
        stack.enter_context(patch.object(scene.service.driver,'strategy_balance',balance.strategy_balance,create=True))
        server=stack.enter_context(m4_runtime.make_m4_runtime_server(0,revision=scene.package.revision,
            operations=ops,account_center=scene.book.center,workbench_platform=host,original_reads=host.reads))
        server.frontend_updates=None
        server.refresh_installed_runtime=lambda:host.attach(ops)
        server.refresh_installed_runtime()
        live=ops.live_strategies
        sid=spec['id']
        with live.db.connect(write=True) as db:
            db.execute("INSERT INTO live_strategies(id,revision,spec,status,created,updated,command_id) VALUES(?,?,?,'ACTIVE',?,?,?)",
                       (sid,spec['revision'],json.dumps(spec),live.clock(),live.clock(),decision))
        prefix='/api/operations/v1/live-strategies'
        base=server.RequestHandlerClass
        class IsolatedHandler(base):
            def do_POST(self):
                if urlsplit(self.path).path not in {prefix+'/'+sid+'/control',prefix+'/'+sid+'/balance'}:
                    return self._json(403,{'error':'隔离验收仅开放这份测试策略的操作。'})
                return super().do_POST()

            def do_GET(self):
                if urlsplit(self.path).path=='/isolated':
                    if not self._same_origin():
                        return self._json(403,{'error':'仅限本机。'})
                    data=(f'<meta charset="utf-8"><title>策略隔离验收</title><script>'
                          f'const token=location.hash.slice(1);if (/^[a-f0-9]{{64}}$/.test(token)){{'
                          f'sessionStorage.setItem("m4-dashboard-access",token);location.replace("/#live-strategies/{sid}");'
                          f'}}</script>').encode()
                    self.send_response(200)
                    self.send_header('Content-Type','text/html; charset=utf-8')
                    self.send_header('Cache-Control','no-store')
                    self.send_header('Content-Length',str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                return super().do_GET()
        server.RequestHandlerClass=IsolatedHandler
        stack.enter_context(live.workers(server))
        headers={'X-Dashboard-Request':'browser','X-Alpha-Workspace-Owner':entry}
        headers['X-Dashboard-CSRF']=json.loads(request(server,'/api/dashboard/v1/session',headers))['csrf']
        if exercise is not None:
            return exercise(case, scene, spec, decision, engine, server, headers)
        status=json.loads(request(server,prefix+'/'+sid+'/progress',headers))
        assert status['execution']['lifecycleSupported']
        detail=json.loads(request(server,prefix+'/'+sid,headers))
        assert detail['balanceAvailable'] and detail['controlAvailable']
        request(server,prefix+'/current-operations',headers)
        request(server,prefix+'/'+sid+'/balance',headers)
        shell=request(server,'/',headers)
        assert b'strategy-activities' in shell and '隔离验收 · 模拟账户与交易所'.encode() in shell
        assets='/ui/'+scene.package.revision+'/'
        assert (assets+'app.mjs').encode() in shell
        assert b'freeze-pair' in request(server,assets+'live-strategies.mjs',headers)
        assert b'watchActivities' in request(server,assets+'strategy-activity.mjs',headers)
        if verify:
            from uuid import uuid4
            selected=prefix+'/'+sid
            payload=dict(revision=spec['revision'],action='FREEZE',requestId=str(uuid4()))
            receipt=json.loads(request(server,selected+'/control',headers,payload))
            assert receipt['control']['status'] in ('PENDING','COMPLETED'),receipt
            def choice():
                rows=json.loads(request(server,prefix+'/current-operations',headers))['operations']
                control=json.loads(request(server,selected+'/progress',headers))['control']
                return rows and rows[0]['phase']=='CHOICE' and control['status']=='COMPLETED'
            case.wait(choice,service=scene.service)
            old_group=engine.journal.active()['group']
            handoff=json.loads(request(server,selected+'/balance',headers))['handoff']
            start=dict(action='START_NEW_GROUP',revision=spec['revision'],requestId=str(uuid4()),
                       freezeId=receipt['control']['id'],review=handoff['review'])
            stale=dict(start,requestId=str(uuid4()),review='0'*64)
            assert json.loads(request(server,selected+'/control',headers,stale))['control']['status']=='BLOCKED'
            assert [row[1] for row in scene.world.operations]==['IOC','GTC','CANCEL']
            def submit_start():
                return json.loads(request(server,selected+'/control',headers,start))['control']
            first=submit_start()
            assert first['status'] in ('PENDING','COMPLETED'),first
            assert submit_start()['id']==first['id']
            assert request(server,selected+'/control',headers,dict(start,review='1'*64),as_response=True)[0]==409
            def completed():
                current=json.loads(request(server,selected+'/progress',headers))['control']
                assert current['status']!='BLOCKED',current
                return current['id']==first['id'] and current['status']=='COMPLETED'
            case.wait(completed,service=scene.service,limit=30)
            case.wait(lambda:len(scene.world.operations)>=5,service=scene.service,limit=30)
            assert engine.journal.active()['group']!=old_group
            assert [row[1] for row in scene.world.operations][:5]==['IOC','GTC','CANCEL','IOC','GTC']
            print('通过：冻结撤单、保留原组敞口、开始新交易组与重复提交核对。')
            return
        notice='隔离验收 · 模拟交易所'
        print(notice+'。A 腿已成交，B 腿已挂出。关闭此窗口即可退出。',flush=True)
        url=f'http://127.0.0.1:{server.server_port}/isolated#{entry}'
        if views is not None:
            from uuid import uuid4
            selected=prefix+'/'+sid
            for stage,action in [('running',None),('paused','FREEZE'),('finishing','FINISH')]:
                if action:
                    request(server,selected+'/control',headers,dict(action=action,revision=spec['revision'],requestId=str(uuid4())))
                    def ready():
                        item=json.loads(request(server,selected+'/progress',headers))
                        run=item['execution'].get('lifecycle') or {}
                        return (run.get('mode')==action and run.get('phase')=='CHOICE' and
                                (action=='FINISH' and run.get('offer') or action=='FREEZE' and item['control']['status']=='COMPLETED'))
                    case.wait(ready,service=scene.service)
                paths=dict(session='/api/dashboard/v1/session',catalog=prefix,detail=selected,balance=selected+'/balance',tasks=prefix+'/current-operations')
                replies={key:json.loads(request(server,path,headers)) for key,path in paths.items()}
                replies.update(stage=stage,clock=engine.clock())
                views.append(replies)
            return
        try:
            os.startfile(url)
        except OSError:
            print('请把下面的隔离验收地址复制到本机浏览器。',flush=True)
        print(url,flush=True)
        server.serve_forever()


if __name__=='__main__':
    if '--view-check' in sys.argv:
        import subprocess
        views=[]
        workbench(views=views)
        for snapshot in views:
            subprocess.run(['node',str(Path(__file__).with_name('strategy_lifecycle_view.mjs'))],
                           input=json.dumps(snapshot).encode(),check=True)
    else:
        workbench(verify='--verify' in sys.argv)
