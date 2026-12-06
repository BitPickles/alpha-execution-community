"""Resolve an installed macOS strategy's protected paths without trusting process environment."""
from pathlib import Path
import re
import stat


BASE = Path('/Library/AlphaExecutionCommunity')
SLOTS = 'ws'


def gate_scope_observed(status, workspace):
    return status.get('gateKeyScope')=='VERIFIED' or bool(workspace and status.get('gateKeyScope')=='ACCOUNT_CENTER'
            and status.get('accounts')=={'bitget':'已核对','gate':'已核对'})


def scoped_grant(review_record, marker, decision):
    if (not isinstance(marker,dict) or not isinstance(marker.get('strategyId'),str)
            or not re.fullmatch('ls-[0-9a-f]{32}',marker['strategyId'])
            or not isinstance(marker.get('scopeDigest'),str) or not re.fullmatch('[0-9a-f]{64}',marker['scopeDigest'])
            or type(marker.get('strategyRevision')) is not int or not 1<=marker['strategyRevision']<2**31
            or not isinstance(decision,str) or not re.fullmatch('[0-9a-f]{32}',decision)):
        raise ValueError('WORKSPACE_GRANT_UNVERIFIED')
    return dict(review_record,schema=2,strategyId=marker['strategyId'],strategyRevision=marker['strategyRevision'],
                scopeDigest=marker['scopeDigest'],decision=decision)


class MacWorkspace:
    def __init__(self, sid=None, *, base=BASE):
        if sid is not None and (not isinstance(sid,str) or not re.fullmatch('ls-[0-9a-f]{32}',sid)):
            raise ValueError('WORKSPACE_INSTALL_SCOPE_INVALID')
        self.sid, self.home = sid, base
        self.base = base / SLOTS / sid if sid else base
        self.root = self.base / 'openai-production'
        suffix = '.' + sid[3:] if sid else ''
        self.managed = 'com.alphaexecution.openai.production-managed' + suffix
        self.broker = 'com.alphaexecution.openai.operator' + suffix
        self.control = self.base / 'openai-operator.sock'
        self.socket = Path('/private/tmp') / ('com.alphaexecution.openai.workspace' + suffix + '.sock')

    @classmethod
    def from_file(cls, source):
        # A rooted helper/worker is installed below the root-owned slot. An arbitrary checkout is the legacy client.
        try:
            parts = Path(source).relative_to(BASE/SLOTS).parts
        except ValueError:
            return cls()
        if len(parts)<3 or parts[1] not in ('openai-owner-bootstrap','openai-production'):
            raise ValueError('WORKSPACE_INSTALL_SCOPE_INVALID')
        return cls(parts[0])


def installed_scopes(base=BASE):
    folder = base / SLOTS
    try:
        info = folder.lstat()
    except FileNotFoundError:
        return []
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise ValueError('WORKSPACE_INSTALL_SCOPE_INVALID')
    result=[]
    for path in sorted(folder.iterdir()):
        if re.fullmatch('ls-[0-9a-f]{32}',path.name):
            info=path.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                raise ValueError('WORKSPACE_INSTALL_SCOPE_INVALID')
            result.append(MacWorkspace(path.name,base=base))
    return result


def attach_accounts(execution, authority):
    from .once_authority import _directory, _load, _no_acl, _read
    from .portfolio_accounts import PeerAccounts
    from .production_dashboard import _private_file
    from .production_risk import require
    shared = BASE/'workspace-funds'
    _directory(shared,owner=authority.uid,mode=0o700)
    _no_acl([shared])
    def peers():
        paths = []
        for layout in [MacWorkspace(), *installed_scopes()]:
            directory=layout.root
            if directory==authority.state.parent or not directory.exists():
                continue
            _directory(directory)
            marker=_load(_read(directory/'workspace-install.json',mode=0o440,limit=4096))
            require(marker['source']==authority.grant['source'] and (not layout.sid or marker['strategyId']==layout.sid),
                    'WORKSPACE_PEER_BUILD_REQUIRED')
            _directory(directory/'state',owner=authority.uid,mode=0o700)
            checked=_private_file(directory/'state'/'openai-production-native.sqlite3')
            paths.append(checked)
        return paths
    execution.pair_reservation_path = shared/'pair-reservations.sqlite3'
    execution.portfolio = PeerAccounts(execution.ids,peers)


def reporting_channel(execution, observer, ledger):
    """Called only after the enclosing Unix listener has authenticated the current console owner."""
    from contextlib import closing
    from experiments.dashboard_v2.m4_read_observation import receipt_scope
    from experiments.dashboard_v2.m4_original_reads import active_read_group
    from .production_controls import GROUP_ACTIONS, validate_action
    def read(row):
        action=row.get('action')
        if action=='workspace-history' and row.keys()=={'action','scope','cursor','group'}:
            return 200,ledger.trades(row['scope'],row['cursor'],row['group'])
        if action=='workspace-group-receipt' and row.keys()=={'action','id'}:
            item=execution.operator.receipt(row['id'])
            return 200,dict(id=row['id'],state='RECORDED' if item else 'NOT_FOUND',receipt=item)
        status=observer.status() if action in ('workspace-observation','workspace-group-status',
                                              'workspace-group-control','workspace-group-original') else None
        if action=='workspace-observation' and row.keys()=={'action','id','revision'}:
            binding=(status.get('operator') or {}).get('workspaceStrategy') or {}
            if (binding.get('id'),binding.get('revision'))!=(row['id'],row['revision']):
                return 409,dict(reason='WORKSPACE_BINDING_CHANGED')
            return 200,dict(status=status,ledger=ledger.snapshot(status))
        if action=='workspace-group-status' and row.keys()=={'action','group'}:
            scope=receipt_scope(status)
            return 200,dict(status=status if scope and scope[0]==row['group'] else None)
        if action=='workspace-group-control' and row.keys()=={'action','command'}:
            command=row['command']
            if not validate_action(command) or command['action'] not in GROUP_ACTIONS:
                return 400,dict(status='BLOCKED',reason='INVALID_REQUEST')
            # The native operator verifies group, original IDs, command idempotency and final wire checks.
            return execution.operator.request(command)
        if action=='workspace-group-original' and row.keys()=={'action','group','revision'}:
            scope=row['group'],row['revision']
            if active_read_group(status)!=scope:
                return 409,dict(status='UNAVAILABLE',reason='GROUP_CHANGED')
            from experiments.dashboard_v2.m4_original_read_worker import bind_group,inspect_venues
            from integrations.nautilus.phase2.persistence import DurableNativeStore
            with closing(DurableNativeStore(execution.store.path,read_only=True)) as store:
                bound=bind_group(store,scope[0],execution.ids)
            venues=inspect_venues(execution.bridges,execution.ids,bound)
            if active_read_group(observer.status())!=scope:
                return 409,dict(status='UNAVAILABLE',reason='GROUP_CHANGED')
            return 200,dict(status='OBSERVED',group=scope[0],sourceRevision=scope[1],venues=venues)
        return None
    return read
