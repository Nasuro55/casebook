"""Command-line access to the local intake workflow."""

import argparse
import json
from pathlib import Path

from .catalog import intake_inventory
from .filing import prepare_materials
from .intake import import_source
from .material_identity import material_day, usable_name
from .store import Store


def main():
    parser = argparse.ArgumentParser(description='病例资料解析和分类入库')
    parser.add_argument('--data', type=Path)
    commands = parser.add_subparsers(dest='command', required=True)
    intake = commands.add_parser('ingest', help='导入目录或压缩包')
    intake.add_argument('source', type=Path)
    intake.add_argument('--name')
    intake.add_argument('--day')
    intake.add_argument('--zip-encoding')
    commands.add_parser('organize', help='整理已有归档')
    args = parser.parse_args()
    store = Store(args.data)
    if args.command == 'organize':
        result = prepare_materials(store, deep=False, ocr=False)
    else:
        name, day = usable_name(args.name), material_day(args.day)
        if (args.name and not name) or (args.day and not day):
            parser.error('姓名或日期格式无效')
        batch = import_source(store, args.source, zip_encoding=args.zip_encoding, link_patients=True)
        if not batch['active'] or batch['status'] == 'failed':
            parser.error('清点失败，请检查来源')
        result = {'batch_id': batch['batch_id'],
                  **prepare_materials(store, batch['batch_id'], name=name, day=day)}
        result['inventory'] = intake_inventory(store, batch['batch_id'])
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
