"""Public failure reasons and bounded diagnostics for local strategy preparation."""
import errno
import os
import sqlite3


STAGES = {
    'prepare': '准备本机执行服务',
    'workspace': '创建本机执行目录',
    'accounts': '核对已保存的账户',
    'signers': '保存本机账户配置',
    'ledger': '打开本机交易账本',
    'publish': '安装本机执行资料',
    'startup': '启动本机执行服务',
}


class PreparationFailure(RuntimeError):
    def __init__(self, stage, error, *, code=None, message=None):
        details = {'stage': stage, 'errorType': type(error).__name__}
        trace = error.__traceback__
        if trace is not None:
            while trace.tb_next is not None:
                trace = trace.tb_next
            frame = trace.tb_frame.f_code
            details['location'] = f'{os.path.basename(frame.co_filename)}:{frame.co_name}:{trace.tb_lineno}'
        number, win = getattr(error, 'errno', None), getattr(error, 'winerror', None)
        for key, value in [('errno', number), ('winerror', win), ('sqliteCode', getattr(error, 'sqlite_errorcode', None))]:
            if isinstance(value, int):
                details[key] = value
        filename = getattr(error, 'filename', None)
        if isinstance(filename, (str, bytes, os.PathLike)):
            details['pathLength'] = len(os.fsdecode(filename))
        if code is None:
            if win == 206 or number == errno.ENAMETOOLONG:
                code, cause = 'PREPARATION_PATH_TOO_LONG', '文件路径过长'
            elif isinstance(error, PermissionError) or win == 5:
                code, cause = 'PREPARATION_ACCESS_DENIED', '本机拒绝文件访问'
            elif number == errno.ENOSPC or win == 112 or details.get('sqliteCode') == sqlite3.SQLITE_FULL:
                code, cause = 'PREPARATION_DISK_FULL', '磁盘空间不足'
            elif isinstance(error, FileNotFoundError):
                code, cause = 'PREPARATION_FILE_MISSING', '找不到所需文件或目录'
            elif isinstance(error, sqlite3.Error):
                code, cause = 'PREPARATION_DATABASE_ERROR', '数据库读写失败'
            elif isinstance(error, TimeoutError):
                code, cause = 'PREPARATION_TIMED_OUT', '等待响应超时'
            else:
                code, cause = 'PREPARATION_FAILED', '此步骤未完成'
            message = f'{STAGES[stage]}失败。{cause}。'
        super().__init__(message)
        self.details = details
        self.result = dict(status='BLOCKED', code=code, message=message)
