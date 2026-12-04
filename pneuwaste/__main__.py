"""离线命令行入口。"""
import argparse
import json
import sqlite3
import sys
from pathlib import Path

from . import convey, intake, station
from .report import report
from .store import Conflict, Reject, Store

DOMAINS = {'intake': intake.HANDLERS.keys(), 'convey': convey.HANDLERS.keys() | {'arrive'},
           'station': station.HANDLERS.keys()}


class DemonstrationFailure(RuntimeError):
    pass


def interrupted_write(checkpoint):
    if checkpoint != '续送登记后、实物分录前':
        raise ValueError('演示故障位置不符')
    raise DemonstrationFailure('模拟续送登记后的写入中断')


def read_fixture(path, domain=None):
    document = json.loads(Path(path).read_text(encoding='utf-8'))
    if not isinstance(document, dict):
        raise ValueError('夹具须为 JSON 对象')
    events = document['events']
    setup = document.get('setup', [])
    for items in (setup, events):
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise ValueError('事件序列须由 JSON 对象组成')
    if domain and any(item.get('kind') not in DOMAINS[domain] for item in events):
        raise ValueError('作业事件与入口不符')
    return document, setup + events


def run_fixture(store, path, domain=None, demo=False):
    fixture, events = read_fixture(path, domain)
    failure = fixture.get('simulate_failure') if demo else None
    receipts = []
    diagnostics = []
    for event in events:
        if event['id'] == failure:
            before = store.snapshot()
            try:
                store.apply(event, fault=interrupted_write)
            except DemonstrationFailure as exc:
                if store.snapshot() != before:
                    raise RuntimeError('演示事务回滚校验失败') from exc
                diagnostics.append({'event': failure, '裁定': str(exc), 'rollback': True})
        receipts.append(store.apply(event))
    return {'案例': fixture.get('name'), '回执': receipts, '恢复验证': diagnostics}


def parser():
    root = argparse.ArgumentParser(prog='python3 -B -m pneuwaste', description='城区地下气力垃圾收集作业台（离线）')
    commands = root.add_subparsers(dest='command', required=True, title='作业入口')
    for name, help_text in {'intake': '投料、蓄仓与隔离复检', 'convey': '管网预留、输送与接班',
                            'station': '中央站接收、处置、换箱与转位单核销', 'demo': '执行三条跨系统演示',
                            'report': '输出一致快照和实物账', 'audit': '在空库重放并核对'}.items():
        item = commands.add_parser(name, help=help_text, description=help_text)
        item.add_argument('--db', required=True, metavar='路径', help='SQLite 数据库路径')
        if name in DOMAINS:
            item.add_argument('--fixture', required=True, metavar='文件', help='UTF-8 JSON 作业夹具')
    return root


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        with Store(args.db) as store:
            if args.command == 'report':
                result = report(store)
            elif args.command == 'audit':
                result = store.audit()
            elif args.command == 'demo':
                folder = Path(__file__).with_name('data')
                result = {'演示': [run_fixture(store, path, demo=True) for path in sorted(folder.glob('*.json'))],
                          '明细': report(store)}
            else:
                result = run_fixture(store, args.fixture, args.command)
    except (OSError, sqlite3.Error, Conflict, Reject, ValueError, KeyError) as exc:
        print(json.dumps({'错误': str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if args.command == 'audit' and not result['ok'] else 0


if __name__ == '__main__':
    raise SystemExit(main())
