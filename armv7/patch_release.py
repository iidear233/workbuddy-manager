#!/usr/bin/env python3
"""Apply fork-specific ARMv7 patches to an extracted upstream release tree.

The fork does not ship a fork-wide copy of upstream's server/ tree: the
workflow fetches the matching upstream Release and calls this script to apply
small, strictly-checked patches.  Any upstream refactor that changes one of
the anchors makes the build fail instead of silently producing a mismatched
update system.
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO_DEFAULT_OLD = "'ithtelab/workbuddy-manager'"
REPO_DEFAULT_NEW = "'iidear233/workbuddy-manager'"
PSYCOPG_OLD = 'psycopg[binary]>='
PSYCOPG_NEW = 'psycopg>='

START_UPDATE_OLD = """    if source not in ('release', 'uploaded'):
        return False, '参数不合法'
    package_path: Path | None = None
"""
START_UPDATE_NEW = """    if source not in ('release', 'uploaded'):
        return False, '参数不合法'
    if os.environ.get('WB_UPDATE_MODE', '').strip().lower() == 'image':
        from . import image_update
        return image_update.start_update(target, source=source)
    package_path: Path | None = None
"""

READ_STATUS_OLD = """    # 出口兜底：旧版本写在 update-status.json 里的日志可能带过凭据，读取时统一洗一遍。
"""
READ_STATUS_NEW = """    if os.environ.get('WB_UPDATE_MODE', '').strip().lower() == 'image':
        try:
            from . import image_update
            image_update.apply_status(status)
        except Exception:  # noqa: BLE001
            pass
    # 出口兜底：旧版本写在 update-status.json 里的日志可能带过凭据，读取时统一洗一遍。
"""

CLEAR_STATUS_OLD = """    if _lock_active():
        # 运行中清状态会让前端把「正在更新」看丢；等它结束（或锁过期）再清。
        return False, '更新正在进行中，等它结束后再清除'
"""
CLEAR_STATUS_NEW = """    if os.environ.get('WB_UPDATE_MODE', '').strip().lower() == 'image':
        try:
            from . import image_update
            if image_update.is_running():
                return False, '镜像更新正在进行中，等它结束后再清除'
        except Exception:  # noqa: BLE001
            pass
    if _lock_active():
        # 运行中清状态会让前端把「正在更新」看丢；等它结束（或锁过期）再清。
        return False, '更新正在进行中，等它结束后再清除'
"""

UPDATER_MAIN_OLD = """def main() -> int:
    parser = argparse.ArgumentParser(description='WorkBuddy Manager 更新')
"""
UPDATER_MAIN_NEW = """def main() -> int:
    if os.environ.get('WB_UPDATE_MODE', '').strip().lower() == 'image':
        print('当前为预编译镜像模式：请通过面板一键更新，或在宿主机执行 '
              'docker compose pull 与 up -d --no-build。', file=sys.stderr)
        return 2
    parser = argparse.ArgumentParser(description='WorkBuddy Manager 更新')
"""


def replace_once(path: Path, old: str, new: str, label: str) -> None:
    text = path.read_text(encoding='utf-8')
    count = text.count(old)
    if count != 1:
        raise SystemExit(f'{path}: expected exactly one occurrence of {label}, found {count}')
    path.write_text(text.replace(old, new), encoding='utf-8')


def apply(root: Path) -> None:
    root = root.resolve()
    required = [
        root / 'deploy' / 'update.py',
        root / 'server' / 'deploy' / 'update.py',
        root / 'server' / 'services' / 'updater.py',
        root / 'server' / 'requirements.txt',
        root / 'server' / 'services' / 'image_update.py',
        root / 'server' / 'deploy' / 'image_update_helper.py',
    ]
    missing = [str(path) for path in required if not path.is_file()]
    if missing:
        raise SystemExit('Release tree is missing fork update files: ' + ', '.join(missing))

    for rel in ('deploy/update.py', 'server/deploy/update.py', 'server/services/updater.py'):
        replace_once(root / rel, REPO_DEFAULT_OLD, REPO_DEFAULT_NEW,
                     'upstream repository default')

    req = root / 'server' / 'requirements.txt'
    replace_once(req, PSYCOPG_OLD, PSYCOPG_NEW, 'psycopg[binary] requirement')

    updater = root / 'server' / 'services' / 'updater.py'
    replace_once(updater, START_UPDATE_OLD, START_UPDATE_NEW, 'start_update image hook')
    replace_once(updater, READ_STATUS_OLD, READ_STATUS_NEW, 'read_status image hook')
    replace_once(updater, CLEAR_STATUS_OLD, CLEAR_STATUS_NEW, 'clear_status image hook')

    for rel in ('deploy/update.py', 'server/deploy/update.py'):
        replace_once(root / rel, UPDATER_MAIN_OLD, UPDATER_MAIN_NEW,
                     'source-updater CLI image-mode guard')


if __name__ == '__main__':
    if len(sys.argv) != 2:
        raise SystemExit('usage: patch_release.py <release-tree>')
    apply(Path(sys.argv[1]))
