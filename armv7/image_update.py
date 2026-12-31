"""One-click prebuilt-image updates for the ARMv7 fork.

The upstream updater replaces files inside the manager container.  This
module adds a fork-only mode (``WB_UPDATE_MODE=image``) that instead asks a
short-lived helper container to pull new prebuilt ARMv7 images, update the
Compose ``.env`` image references, recreate the target services and wait for
health (with rollback).

The helper is launched outside the Compose services it replaces, so
recreating ``workbuddy-manager`` does not kill the update process.  All
paths and image names are derived from Docker/Compose metadata and the
trusted release metadata; the HTTP API only chooses a fixed target enum.
"""
from __future__ import annotations

import json
import os
import re
import socket
import stat
import subprocess
import tempfile
import time
from pathlib import Path, PurePosixPath

HELPER_NAME = 'workbuddy-image-updater'
HELPER_SCRIPT_IN_IMAGE = '/app/server/deploy/image_update_helper.py'
JOB_FILE_NAME = 'image-update-job.json'
STATUS_FILE_NAME = 'update-status.json'
DOCKER_SOCKET = '/var/run/docker.sock'
UPLOADED_UNSUPPORTED = (
    '预编译镜像模式不支持离线源码升级包；请使用在线更新，'
    '或在宿主机拉取新的 ARMv7 镜像后执行 up -d --no-build。'
)
HEARTBEAT_STALE_SECONDS = 25.0

ALLOWED_REPOS = {
    'workbuddy-manager': 'ghcr.io/iidear233/workbuddy-manager',
    'workbuddy2api': 'ghcr.io/iidear233/workbuddy2api',
}
SERVICE_ENV_KEYS = {
    'workbuddy-manager': 'WB_MANAGER_IMAGE',
    'workbuddy2api': 'WB_UPSTREAM_IMAGE',
}
SERVICE_CONTAINERS = {
    'workbuddy-manager': 'workbuddy-manager',
    'workbuddy2api': 'workbuddy2api',
}
_RELEASE_TAG_RE = re.compile(r'^v?[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.-]+)?$')
_IMAGE_TAG_RE = re.compile(r'^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$')
_PROJECT_RE = re.compile(r'^[a-z0-9][a-z0-9_.-]{0,63}$')
_UPSTREAM_ID_RE = re.compile(r'<!--\s*upstream-id:\s*([0-9a-f]{64})\s*-->')
_PROXY_CRED_RE = re.compile(r'(?i)(https?|socks5h?|socks4)://[^/@\s]+@')


def _redact(value: object) -> str:
    return _PROXY_CRED_RE.sub(r'\1://***@', str(value or ''))


def _docker(args: list[str], *, timeout: int = 30) -> tuple[int, str]:
    kwargs = {
        'capture_output': True,
        'text': True,
        'errors': 'replace',
        'timeout': timeout,
    }
    try:
        proc = subprocess.run(['docker', *args], **kwargs)
    except FileNotFoundError:
        return 127, '未找到 docker 命令'
    except subprocess.TimeoutExpired:
        return 124, f'docker 命令超时（{timeout}s）'
    except Exception as exc:  # noqa: BLE001
        return 126, f'{type(exc).__name__}: {exc}'
    return proc.returncode, (proc.stdout or '') + (proc.stderr or '')


def _docker_json(args: list[str], *, timeout: int = 30) -> object | None:
    code, out = _docker(args, timeout=timeout)
    if code != 0:
        return None
    try:
        return json.loads(out)
    except Exception:  # noqa: BLE001
        return None


def parse_image_repo(ref: object) -> str:
    """Return the repository part of an image reference (drop tag/digest)."""
    value = str(ref or '').strip()
    if not value or value.startswith('sha256:'):
        # Image IDs are not usable as repository names.
        return ''
    value = value.split('@', 1)[0]
    last_slash = value.rfind('/')
    last_colon = value.rfind(':')
    if last_colon > last_slash:
        value = value[:last_colon]
    return value.strip()


def image_tag_for_release(latest: object) -> tuple[str, str]:
    """Map a fork Release tag (v2.19.5) to its ARMv7 image tag."""
    latest = str(latest or '').strip()
    if not _RELEASE_TAG_RE.fullmatch(latest):
        raise ValueError('最新版本号格式非法')
    version = latest.lstrip('vV')
    tag = f'{version}-armv7'
    if not _IMAGE_TAG_RE.fullmatch(tag):
        raise ValueError('目标镜像标签格式非法')
    return latest, tag


def _is_abs_posix(value: object) -> bool:
    raw = str(value or '')
    return raw.startswith('/') and '\n' not in raw and '\r' not in raw and ':' not in raw


def _mount_host_path(mounts: object, container_path: object) -> str:
    """Resolve a path inside a container to its host bind-mount path."""
    target = PurePosixPath(str(container_path))
    if not target.is_absolute():
        return ''
    best: tuple[int, str, PurePosixPath, PurePosixPath] | None = None
    if not isinstance(mounts, list):
        return ''
    for mount in mounts:
        if not isinstance(mount, dict):
            continue
        mtype = str(mount.get('Type') or '').lower()
        if mtype not in ('bind', ''):
            continue
        source = str(mount.get('Source') or '')
        dest_raw = str(mount.get('Destination') or '')
        if not source.startswith('/') or not dest_raw.startswith('/'):
            continue
        dest = PurePosixPath(dest_raw)
        if target != dest and dest not in target.parents:
            continue
        rel = target.relative_to(dest)
        host = PurePosixPath(source) / rel
        score = len(dest.parts)
        if best is None or score > best[0]:
            best = (score, str(host), dest, rel)
    return best[1] if best else ''


def _compose_metadata(info: dict) -> dict | None:
    labels = ((info.get('Config') or {}).get('Labels') or {})
    if not isinstance(labels, dict):
        return None
    project = str(labels.get('com.docker.compose.project') or '').strip()
    working_dir = str(labels.get('com.docker.compose.project.working_dir') or '').strip()
    config_files_raw = str(labels.get('com.docker.compose.project.config_files') or '').strip()
    service = str(labels.get('com.docker.compose.service') or '').strip()
    if not project or not _PROJECT_RE.fullmatch(project):
        return None
    if not _is_abs_posix(working_dir):
        return None
    if not config_files_raw:
        return None
    base = PurePosixPath(working_dir)
    files: list[str] = []
    for raw in config_files_raw.split(','):
        raw = raw.strip()
        if not raw:
            continue
        path = PurePosixPath(raw)
        if not path.is_absolute():
            path = base / path
        try:
            rel = path.relative_to(base)
        except ValueError:
            return None
        if not rel.parts or any(part in ('', '.', '..') for part in rel.parts):
            return None
        files.append(str(rel))
    if not files:
        return None
    return {
        'project': project,
        'working_dir': working_dir,
        'compose_files': files,
        'service': service,
    }


def _inspect_container(candidate: str) -> dict | None:
    data = _docker_json(['inspect', candidate], timeout=20)
    if isinstance(data, list) and data and isinstance(data[0], dict):
        return data[0]
    return None


def _find_self_container() -> tuple[str, dict] | None:
    candidates: list[str] = []
    for candidate in (
        socket.gethostname(),
        os.environ.get('WB_MANAGER_CONTAINER', ''),
        'workbuddy-manager',
    ):
        candidate = str(candidate or '').strip()
        if candidate and candidate not in candidates:
            candidates.append(candidate)
    for candidate in candidates:
        info = _inspect_container(candidate)
        if info is None:
            continue
        labels = ((info.get('Config') or {}).get('Labels') or {})
        if str(labels.get('com.docker.compose.service') or '') == 'workbuddy-manager':
            return candidate, info
    return None


def _find_upstream_container(project: str) -> tuple[str, dict] | None:
    code, out = _docker(
        ['ps', '-aq', '--filter', f'label=com.docker.compose.project={project}',
         '--filter', 'label=com.docker.compose.service=workbuddy2api'],
        timeout=20,
    )
    if code != 0:
        return None
    ids = [ln.strip() for ln in out.splitlines() if ln.strip()]
    if not ids:
        return None
    info = _inspect_container(ids[0])
    if info is None:
        return None
    name = str(info.get('Name') or '').strip().lstrip('/')
    if not name:
        return None
    return name, info


def _image_ref_from_info(info: dict) -> str:
    cfg = info.get('Config') or {}
    return str(cfg.get('Image') or '').strip()


def _jobs_build(target: str, latest: str, tag: str, expected_upstream_id: str,
                self_name: str, self_info: dict, compose: dict,
                up_name: str, up_info: dict | None) -> dict:
    services: dict[str, dict] = {}
    if target in ('manager', 'both'):
        ref = _image_ref_from_info(self_info)
        repo = parse_image_repo(ref)
        if repo != ALLOWED_REPOS['workbuddy-manager']:
            raise ValueError('当前管理端镜像不是 fork ARMv7 镜像，无法自动更新')
        services['workbuddy-manager'] = {
            'container': self_name,
            'env_key': SERVICE_ENV_KEYS['workbuddy-manager'],
            'image': f'{ALLOWED_REPOS["workbuddy-manager"]}:{tag}',
        }
    upstream_host_dir = ''
    if target in ('upstream', 'both'):
        if up_info is None or not up_name:
            raise ValueError('未找到正在运行的 workbuddy2api 容器')
        up_ref = _image_ref_from_info(up_info)
        up_repo = parse_image_repo(up_ref)
        if up_repo != ALLOWED_REPOS['workbuddy2api']:
            raise ValueError('当前网关镜像不是 fork ARMv7 镜像，无法自动更新')
        upstream_host_dir = _mount_host_path(up_info.get('Mounts'), '/conf')
        if not upstream_host_dir:
            raise ValueError('网关容器没有挂载持久化的 /conf 数据目录，已拒绝更新')
        services['workbuddy2api'] = {
            'container': up_name,
            'env_key': SERVICE_ENV_KEYS['workbuddy2api'],
            'image': f'{ALLOWED_REPOS["workbuddy2api"]}:{tag}',
        }

    mounts = self_info.get('Mounts')
    data_volume = _mount_host_path(mounts, '/opt/workbuddy')
    host_data_dir = _mount_host_path(mounts, '/opt/workbuddy/manager')
    if not data_volume or not host_data_dir:
        raise ValueError('管理端未挂载持久化的 /opt/workbuddy 数据目录，已拒绝重建')
    if not _is_abs_posix(data_volume) or not _is_abs_posix(host_data_dir):
        raise ValueError('数据目录宿主机路径非法')
    # Manager recreation must not discard persisted manager DB/auth/upstream config.
    if target in ('manager', 'both'):
        for required in ('/opt/workbuddy/manager',
                         '/opt/workbuddy/workbuddy2api/config.json',
                         '/opt/workbuddy/workbuddy2api/auths'):
            if not _mount_host_path(mounts, required):
                raise ValueError('管理端持久化数据挂载不完整，已拒绝重建')

    return {
        'schema': 1,
        'target': target,
        'version': latest,
        'tag': tag,
        'project': compose['project'],
        'compose_files': compose['compose_files'],
        'env_file': '.env',
        'data_volume': data_volume,
        'manager_host_data_dir': host_data_dir,
        'upstream_host_dir': upstream_host_dir,
        'expected_upstream_id': expected_upstream_id,
        'services': services,
    }


def _load_app():
    # Imported lazily so this module stays importable in isolated tests.
    from .. import config  # type: ignore[import-not-found]
    from . import updater  # type: ignore[import-not-found]
    return config, updater


def _data_dir() -> Path:
    try:
        config, _ = _load_app()
        return Path(config.DATA_DIR)
    except Exception:  # noqa: BLE001
        return Path(os.environ.get('WB_DATA_DIR') or '/opt/workbuddy/manager')


def _read_status_file() -> dict | None:
    path = _data_dir() / STATUS_FILE_NAME
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001
        return None


def _helper_container_running() -> bool:
    code, out = _docker(['inspect', '--format', '{{.State.Running}}', HELPER_NAME], timeout=8)
    return code == 0 and out.strip().lower() == 'true'


def _heartbeat_fresh(data: dict) -> bool:
    try:
        hb = float(data.get('heartbeat_at') or 0)
    except (TypeError, ValueError):
        return False
    return hb > 0 and time.time() - hb <= HEARTBEAT_STALE_SECONDS


def is_running() -> bool:
    data = _read_status_file()
    if isinstance(data, dict) and data.get('mode') == 'image' and data.get('running'):
        if _heartbeat_fresh(data):
            return True
    return _helper_container_running()


def apply_status(status: dict) -> None:
    """Overlay image-helper state onto upstream ``read_status()`` output."""
    data = _read_status_file()
    if not isinstance(data, dict) or data.get('mode') != 'image':
        return
    alive = bool(data.get('running')) and _heartbeat_fresh(data)
    if data.get('running') and not alive:
        # Last-resort check: the heartbeat thread could have been delayed only
        # in pathological load; a still-running named helper container wins.
        alive = _helper_container_running()
    status['mode'] = 'image'
    status['executor'] = 'image-helper'
    if data.get('running'):
        status['running'] = bool(alive)
        if alive:
            status['ok'] = None
            status['step'] = str(data.get('step') or '')
        else:
            status['ok'] = False
            status['step'] = '镜像更新辅助进程已中断，请检查日志后重试'
    else:
        status['running'] = False
        status['ok'] = data.get('ok')
        status['step'] = str(data.get('step') or '')
    for key in ('target', 'target_version', 'tag', 'started_at', 'finished_at',
                'duration', 'heartbeat_at', 'logs'):
        if key in data:
            status[key] = data[key]
    if not isinstance(status.get('logs'), list):
        status['logs'] = []


def _write_json_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f'.{path.name}.', suffix='.tmp', dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            json.dump(data, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _initial_status(target: str, latest: str, tag: str) -> dict:
    now = time.time()
    return {
        'mode': 'image',
        'executor': 'image-helper',
        'running': True,
        'ok': None,
        'target': target,
        'target_version': latest.lstrip('vV'),
        'tag': tag,
        'step': '正在启动镜像更新辅助器',
        'logs': [],
        'started_at': int(now),
        'finished_at': None,
        'duration': 0,
        'heartbeat_at': now,
        'pid': None,
    }


def _docker_run_helper(self_image: str, helper_script: str,
                       compose_dir: str, host_data_dir: str) -> tuple[bool, str]:
    for label, value in (
        ('Compose 目录', compose_dir),
        ('管理端数据目录', host_data_dir),
        ('Docker socket', DOCKER_SOCKET),
    ):
        if not _is_abs_posix(value):
            return False, f'{label}路径非法'
    if not self_image or not helper_script:
        return False, '缺少当前管理端镜像或辅助更新脚本路径'
    args = [
        'run', '-d', '--rm', '--name', HELPER_NAME,
        '--user', '0:0', '--network', 'none',
        '-v', f'{DOCKER_SOCKET}:/var/run/docker.sock',
        '-v', f'{compose_dir}:/host-compose:rw',
        '-v', f'{host_data_dir}:/host-data:rw',
        '--entrypoint', 'python',
        self_image,
        helper_script,
        f'/host-data/{JOB_FILE_NAME}',
    ]
    code, out = _docker(args, timeout=60)
    if code != 0:
        tail = [ln.strip() for ln in out.splitlines() if ln.strip()][-3:]
        detail = _redact('；'.join(tail)) if tail else f'exit {code}'
        return False, f'启动镜像更新辅助容器失败：{detail}'
    return True, out.strip()


def _record_failure(target: str, latest: str, tag: str, message: str) -> None:
    data = _initial_status(target, latest, tag)
    data.update(running=False, ok=False, step=message,
                finished_at=int(time.time()), heartbeat_at=time.time())
    try:
        _write_json_atomic(_data_dir() / STATUS_FILE_NAME, data)
    except Exception:  # noqa: BLE001
        pass


def start_update(target: str, *, source: str = 'release') -> tuple[bool, str]:
    """Start a prebuilt-image update through the one-shot helper container."""
    if target not in ('manager', 'upstream', 'both'):
        return False, '参数不合法'
    if source != 'release':
        return False, UPLOADED_UNSUPPORTED
    try:
        config, updater = _load_app()
    except Exception as exc:  # noqa: BLE001
        return False, f'加载更新模块失败：{type(exc).__name__}'

    code, out = _docker(['info'], timeout=15)
    if code != 0:
        return False, (
            '当前环境无法操作 Docker（未启用 Docker socket 或 Docker CLI 不可用）。'
            '请在 Compose 的 .env 设置 WB_DOCKER_SOCKET=/var/run/docker.sock 并重建管理端；'
            '或改为在宿主机执行 docker-compose pull && up -d --no-build。')
    if is_running():
        return False, '已有镜像更新任务正在执行'

    try:
        checked = updater.check_updates(force=True)
    except Exception as exc:  # noqa: BLE001
        return False, f'检查最新版本失败：{_redact(exc)}'
    manager = checked.get('manager') if isinstance(checked, dict) else None
    if not isinstance(manager, dict):
        return False, '检查最新版本失败：返回格式异常'
    if manager.get('error'):
        return False, f'检查最新版本失败：{manager.get("error")}'
    if manager.get('stale'):
        return False, '最新版本检查失败（当前只有旧缓存），请稍后重试'
    latest = str(manager.get('latest') or '').strip()
    if not latest:
        return False, '未能获取最新版本'
    current = str(updater.current_version() or '')
    try:
        is_newer = bool(updater._version_newer(latest, current))  # noqa: SLF001
    except Exception:  # noqa: BLE001
        is_newer = False
    if not is_newer:
        return False, f'当前已是最新版本（{current}），无需更新'
    if manager.get('assets_ready') is False:
        return False, '最新版本产物尚未就绪，请稍后重试'
    try:
        latest, tag = image_tag_for_release(latest)
    except ValueError as exc:
        return False, str(exc)

    found_self = _find_self_container()
    if found_self is None:
        return False, '未找到由 Docker Compose 启动的管理端容器，镜像更新仅支持 Compose 容器部署'
    self_candidate, self_info = found_self
    self_name = str(self_info.get('Name') or '').strip().lstrip('/') or self_candidate
    compose = _compose_metadata(self_info)
    if compose is None:
        return False, '无法从管理端容器读取 Compose 项目/目录信息'
    if compose['service'] != 'workbuddy-manager':
        return False, '当前容器不是 workbuddy-manager 服务，已拒绝更新'

    up_name = ''
    up_info = None
    if target in ('upstream', 'both'):
        found_up = _find_upstream_container(compose['project'])
        if found_up is None:
            return False, '未找到同一 Compose 项目中的 workbuddy2api 容器'
        up_name, up_info = found_up

    expected_id = ''
    try:
        cache_data = updater._read_cache() if hasattr(updater, '_read_cache') else {}  # noqa: SLF001
        cache_manager = cache_data.get('manager') if isinstance(cache_data, dict) else None
        if isinstance(cache_manager, dict):
            expected_id = str(cache_manager.get('upstream_id') or '').strip()
    except Exception:  # noqa: BLE001
        expected_id = ''
    if expected_id and not re.fullmatch(r'[0-9a-f]{64}', expected_id):
        expected_id = ''
    if not expected_id:
        release_notes = str(manager.get('release_notes') or '')
        found_id = _UPSTREAM_ID_RE.search(release_notes)
        expected_id = found_id.group(1) if found_id else ''
    try:
        job = _jobs_build(target, latest, tag, expected_id,
                          self_name, self_info, compose, up_name, up_info)
    except ValueError as exc:
        return False, str(exc)

    helper_script = str(Path(__file__).resolve().parents[1] / 'deploy' / 'image_update_helper.py')
    if not Path(helper_script).is_file():
        return False, '当前镜像缺少镜像更新辅助脚本，请先在宿主机升级到带该功能的镜像'

    self_image = str(self_info.get('Image') or '').strip()
    if not self_image:
        return False, '无法读取当前管理端镜像 ID'

    data_dir = Path(config.DATA_DIR)
    host_data_dir = job['manager_host_data_dir']
    compose_dir = compose['working_dir']
    job_path = data_dir / JOB_FILE_NAME
    try:
        _write_json_atomic(job_path, job)
        _write_json_atomic(data_dir / STATUS_FILE_NAME, _initial_status(target, latest, tag))
    except Exception as exc:  # noqa: BLE001
        return False, f'写入镜像更新任务失败：{type(exc).__name__}'

    # A stale exited helper blocks --name reuse; remove it only when not running.
    code, out = _docker(['inspect', '--format', '{{.State.Running}}', HELPER_NAME], timeout=8)
    if code == 0 and out.strip().lower() != 'true':
        _docker(['rm', '-f', HELPER_NAME], timeout=15)

    ok, detail = _docker_run_helper(self_image, helper_script, compose_dir, host_data_dir)
    if not ok:
        _record_failure(target, latest, tag, detail)
        return False, detail
    return True, f'预编译镜像更新已开始（{latest}，目标：{target}）'
