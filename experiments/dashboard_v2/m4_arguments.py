"""Serve protected M4 status and owner-only controls to Dashboard V2."""

from argparse import ArgumentParser, SUPPRESS
from pathlib import Path
import sys


PORT = 8913


def argument_parser():
    from account_center.runtime import args_for as account_args
    from experiments.two_leg.runtime import args_for as terminal_args
    from monitoring.runtime import args_for as monitor_args
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=PORT)
    parser.add_argument('--revision', help='full commit SHA of the staged Dashboard release')
    parser.add_argument('--operator-stage', type=Path)
    parser.add_argument('--operator-source')
    parser.add_argument('--operator-depth-first',action='store_true')
    parser.add_argument('--operator-first-venue-close',action='store_true')
    # Existing launch agents may still carry retired options. They never select a peer, open a port or run a historical action.
    parser.add_argument('--operator-gate-exit', action='store_true', help=SUPPRESS)
    parser.add_argument('--observation-export-port', help=SUPPRESS)
    parser.add_argument('--observation-export-origin', help=SUPPRESS)
    parser.add_argument('--observation-export-dir', help=SUPPRESS)
    parser.add_argument('--operations-dir', type=Path, help='当前部署的策略和访问授权目录')
    parser.add_argument('--dashboard-access', choices=['local'], default='local', help=SUPPRESS)
    parser.add_argument('--windows-background', action='store_true', help=SUPPRESS)
    parser.add_argument('--operations-m4-status-file', type=Path, help=SUPPRESS)
    parser.add_argument('--demo-quote-port', type=int, help=SUPPRESS)
    account_args(parser)
    terminal_args(parser)
    monitor_args(parser)
    if sys.platform == 'win32':
        from .windows_manual import _known_folder
        base = _known_folder(28) / 'AlphaExecutionCommunity'
        public = base / 'Dashboard' / 'public'
        parser.set_defaults(monitor_dir=public / 'monitoring', account_center_mode='private-readonly',
                            account_center_dir=base / 'account-center-v1', trade_terminal_dir=public / 'terminal')
    else:
        base = Path.home() / 'Library/Application Support/AlphaExecutionCommunity'
        parser.set_defaults(monitor_dir=base / 'Monitoring', operations_dir=base / 'Workspace',
                            account_center_mode='private-readonly', account_center_dir=base / 'AccountCenter',
                            trade_terminal_dir=base / 'TradeTerminal')
    return parser
