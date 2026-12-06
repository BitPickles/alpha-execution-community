"""Route each local owner's decision to its own launchd-verified worker and credential leases."""
from threading import RLock

from lib.workspace_trades import arguments, history_groups, merge_filled_groups, merge_fills, page
from experiments.openai_arbitrage.mac_workspaces import MacWorkspace, installed_scopes
from experiments.openai_arbitrage.workspace_binding import specification
from .workspace_install import layout_for, scope_locator


class MacStrategyDrivers:
    isolated = False

    def __init__(self, server):
        self.server, self.lock, self.drivers = server, RLock(), {}
        self.primary = self._driver(MacWorkspace(),start=True)

    def _driver(self, layout, *, start=False):
        from .live_strategy_driver import mac_driver
        with self.lock:
            driver = self.drivers.get(layout.sid)
            if driver is None:
                driver = mac_driver(self.server,layout)
            if start and not driver.workers:
                self.drivers[layout.sid] = driver
                driver.workers.append(driver.signer_listener)
                driver.signer_listener.start()
                driver.start()
        return driver

    def for_strategy(self, raw):
        spec = specification(raw)
        layout = layout_for(spec)
        return self._driver(layout,start=bool(scope_locator(layout))) if layout.sid else self.primary

    def installation_blocker(self):
        return self.primary.installation_blocker()

    def inspect(self,spec):
        return self.for_strategy(spec).inspect(spec)

    def prepare(self,spec):
        return self.for_strategy(spec).prepare(spec)

    def confirm(self,spec,decision,token):
        return self.for_strategy(spec).confirm(spec,decision,token)

    def lookup_for(self,spec,identifier):
        return self.for_strategy(spec).lookup(identifier)

    def lookup(self,identifier):
        from .live_strategy_driver import _receipt
        code,data=self.request(dict(action='workspace-receipt',id=identifier))
        if code!=200:
            raise ValueError('WORKSPACE_RECEIPT_UNVERIFIED')
        return _receipt(data['receipt'],identifier) if data['state']=='RECORDED' else None

    def request(self,row):
        if row.get('spec'):
            return self.for_strategy(row['spec']).request(row)
        if row.get('action') not in ('workspace-receipt','paired-receipt','paired-close-receipt'):
            return self.primary.request(row)
        found, missing = [], False
        for layout in [MacWorkspace(), *installed_scopes()]:
            marker = scope_locator(layout)
            if not marker or not self.server.operations.live_strategies.installed_spec(marker):
                continue
            try:
                code,item=self._driver(layout,start=True).request(row)
                if code!=200:
                    missing=True
                elif item['state']=='RECORDED':
                    found.append(item)
            except (OSError,RuntimeError,ValueError):
                missing=True
        if len(found)>1 or not found and missing:
            raise ValueError('WORKSPACE_RECEIPT_UNVERIFIED')
        return 200,found[0] if found else dict(id=row['id'],state='NOT_FOUND',receipt=None)

    def extra_drivers(self):
        for layout in installed_scopes():
            marker=scope_locator(layout)
            if marker and self.server.operations.live_strategies.installed_spec(marker):
                yield self._driver(layout,start=True)

    def workspace_observation(self, raw):
        from .m4_runtime import public_ledger, public_status
        spec=specification(raw)
        code, result=self.for_strategy(spec).request(dict(action='workspace-observation',id=spec['id'],revision=spec['revision']))
        if code!=200:
            return None
        status=public_status(result.get('status'))
        binding=(status.get('operator') or {}).get('workspaceStrategy') if status else None
        if not binding or (binding.get('id'),binding.get('revision'))!=(spec['id'],spec['revision']):
            return None
        return dict(status=status,ledger=public_ledger(result.get('ledger')))

    def _extra_group(self,group):
        from .m4_read_observation import receipt_scope
        from .m4_runtime import public_status
        found=[]
        for driver in self.extra_drivers():
            try:
                code,item=driver.request(dict(action='workspace-group-status',group=group))
                status=public_status(item.get('status')) if code==200 else None
                scope=receipt_scope(status)
                if scope and scope[0]==group:
                    found.append((driver,status))
            except (OSError,RuntimeError,ValueError):
                continue
        if len(found)>1:
            raise ValueError('WORKSPACE_RECEIPT_UNVERIFIED')
        return found[0] if found else (None,None)

    def read_group_status(self,authorization,group):
        from . import m4_runtime
        from .m4_read_observation import receipt_scope
        if not authorization or not m4_runtime._workspace_owner_access(authorization):
            return None
        _,status=self._extra_group(group)
        if status:
            return status
        status=m4_runtime.read_status(authorization)
        scope=receipt_scope(status)
        return status if scope and scope[0]==group else None

    def dispatch_group_operator(self,authorization,command):
        from . import m4_runtime
        from .m4_read_observation import receipt_scope
        if not authorization or not m4_runtime._workspace_owner_access(authorization):
            return 401,dict(status='LOCAL_OWNER_REQUIRED')
        driver,_=self._extra_group(command['group'])
        if driver:
            return driver.request(dict(action='workspace-group-control',command=command))
        scope=receipt_scope(m4_runtime.read_status(authorization))
        if not scope or scope[0]!=command['group']:
            return 409,dict(status='BLOCKED',reason='GROUP_CHANGED')
        return m4_runtime.dispatch_operator(authorization,command)

    def read_operator_receipt(self,authorization,identifier):
        from . import m4_runtime
        if not authorization or not m4_runtime._workspace_owner_access(authorization):
            return None
        found=[]
        for driver in self.extra_drivers():
            code,item=driver.request(dict(action='workspace-group-receipt',id=identifier))
            if code==200 and item.get('id')==identifier and item['state']=='RECORDED':
                found.append(item)
        if len(found)>1:
            raise ValueError('WORKSPACE_RECEIPT_UNVERIFIED')
        return found[0] if found else m4_runtime.read_operator_receipt(authorization,identifier)

    def read_original(self,revision,group,fallback):
        driver,_=self._extra_group(group)
        if driver:
            _,result=driver.request(dict(action='workspace-group-original',group=group,revision=revision))
            return result
        return fallback(revision,group)

    def trade_history(self,primary,scope,cursor=None,group=None):
        arguments(scope,cursor,group)
        readers, rows, returns = [], {}, []
        fills, groups = [], []
        missing = more = False
        for layout in [MacWorkspace(), *installed_scopes()]:
            try:
                marker = scope_locator(layout)
                if marker and scope not in ('all',marker['strategyId']):
                    continue
                if not layout.sid:
                    readers.append(primary)
                elif marker and self.server.operations.live_strategies.installed_spec(marker):
                    def read(s,c,g,driver=self._driver(layout,start=True)):
                        code,result=driver.request(dict(action='workspace-history',scope=s,cursor=c,group=g))
                        if code!=200:
                            raise ValueError('WORKSPACE_WORKER_UNAVAILABLE')
                        return result
                    readers.append(read)
                elif marker:
                    missing=True
            except (OSError,RuntimeError,ValueError):
                missing=True
        for reader in readers:
            try:
                result=reader(scope,cursor,group)
                missing |= result.get('coverage')=='UNAVAILABLE'
                more |= bool(result.get('next'))
                returns.append(result.get('performance'))
                fills.append(result.get('recentFills'))
                if scope=='all' and not cursor and not group:
                    groups.append(history_groups(result))
                for row in result['rows']:
                    if row['id'] in rows or scope!='all' and row.get('strategyId')!=scope:
                        raise ValueError('WORKSPACE_RECEIPT_UNVERIFIED')
                    rows[row['id']]=row
            except (OSError,RuntimeError,ValueError):
                missing=True
        result=page(rows.values(),cursor,more=more)
        if scope=='all' and not cursor and not group:
            result['recentFills'] = merge_fills(fills)
            result['recentGroups'] = merge_filled_groups(groups)
        if scope=='all' and not missing and cursor is None and group is None:
            from lib.settled_returns import combine
            result['performance']=combine(returns)
        return dict(result,coverage='UNAVAILABLE' if missing else 'AVAILABLE')

    def close(self):
        for driver in list(self.drivers.values()):
            driver.close()
