"""Merge source-bound trade receipts for the projection screen, strategy cards and scoped MCP clients."""
import sqlite3
from lib.workspace_trades import GROUP, arguments, history_groups, merge_filled_groups, merge_fills, page
from monitoring.contracts import Problem


def _current_group(server,row):
    if row.get('status') not in ('RECOVERY_REQUIRED','WORKING') or not row.get('strategyId'):
        return row
    try:
        execution = server.operations.live_strategies.progress(server,row['strategyId']).get('execution') or {}
    except (Problem,OSError,RuntimeError,ValueError,sqlite3.Error):
        return row
    progress = execution.get('progress') or {}
    group = progress.get('group') or {}
    if (group.get('group') != row['id'] or progress.get('strategyId')!=row['strategyId']
            or progress.get('strategyRevision')!=row.get('strategyRevision')):
        return row
    result = dict(row,label=progress.get('label'),stage=progress.get('stage'),quantities=group,
                  needsOwner=progress.get('stage')=='NEEDS_OWNER')
    if result['needsOwner']:
        result['recoveryHref'] = '#group/'+row['id']
    return result


def history(server, scope='all', cursor=None, group=None):
    arguments(scope,cursor,group)
    native = getattr(server.operations,'native_runtime',None)
    paired = getattr(server,'paired_strategy_driver',None)
    native_reader = getattr(native,'read_trade_history',None)
    readers = [r for r in (native_reader,getattr(paired,'trade_history',None)) if callable(r)]
    rows, seen = [],set()
    performance = None
    fills, groups = [], []
    missing = not readers or native is not None and not callable(native_reader)
    more = False
    for reader in readers:
        try:
            result = reader(scope,cursor,group)
            if not isinstance(result,dict) or not isinstance(result.get('rows'),list):
                raise ValueError('交易账本未返回明细。')
            missing |= result.get('coverage') == 'UNAVAILABLE'
            if len(readers)==1 and scope=='all' and not cursor and not group:
                performance = result.get('performance')
            more |= bool(result.get('next'))
            accepted = []
            for row in result['rows']:
                if (not isinstance(row,dict) or not isinstance(row.get('id'),str) or not GROUP.fullmatch(row['id'])
                        or 'atMs' not in row or not (type(row['atMs']) is int and row['atMs']>=0 or
                            row['atMs'] is None and row.get('evidenceStatus')=='INCOMPLETE' and row.get('status')=='RECOVERY_REQUIRED')
                        or group and group!=row['id'] or scope!='all' and row.get('strategyId')!=scope):
                    raise ValueError('交易账本归属不能核对。')
                accepted.append(row)
            if scope=='all' and not cursor and not group:
                fills.append(result.get('recentFills'))
                groups.append(history_groups(result))
            for row in accepted:
                if row['id'] not in seen:
                    rows.append(row)
                    seen.add(row['id'])
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            missing = True
    result = page(rows,cursor,more=more)
    if scope=='all' and not cursor and not group:
        result['recentFills'] = merge_fills(fills)
        result['recentGroups'] = merge_filled_groups(groups)
    if native is None and not readers:
        result['ledgerConnection'] = 'NOT_CONNECTED'
    if performance and not missing:
        result['performance'] = performance
    return dict(result,rows=[_current_group(server,row) for row in result['rows']],scope=scope,
                coverage='UNAVAILABLE' if missing else 'AVAILABLE')
