#!/usr/bin/env python3
"""One-shot ARMv7 prebuilt-image updater.

This file is copied into ``server/deploy/image_update_helper.py`` in the
release image.  The manager launches it in a short-lived helper container
outside the Compose services being replaced, so recreating
``workbuddy-manager`` does not kill the update process.

The helper only performs fixed, prebuilt-image operations:

* pull the requested fork ARMv7 images;
* verify platform and ``dev.workbuddy.upstream-id`` labels;
* update the image keys in the Compose project's ``.env``;
* recreate the explicitly selected Compose services with
  ``docker compose up -d --no-build --force-recreate``;
* wait for Docker health checks and roll back to the previous image refs
  if the new containers do not become healthy.

It intentionally never downloads/installs source packages and never runs
pip, npm, Go, or Docker build.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

STATUS_NAME = 'update-status.json'
LOG_NAME = 'update.log'
COMPOSE_DIR = Path('/host-compose')
DATA_DIR = Path('/host-data')

HELPER_NAME = 'workbuddy-image-updater'
JOB_SCHEMA = 1

ALLOWED_SERVICES = ('workbuddy-manager', 'workbuddy2api')
SERVICE_ENV_KEYS = {
    'workbuddy-manager': 'WB_MANAGER_IMAGE',
    'workbuddy2api': 'WB_UPSTREAM_IMAGE',
}
SERVICE_REPOS = {
    'workbuddy-manager': 'ghcr.io/iidear233/workbuddy-manager',
    'workbuddy2api': 'ghcr.io/iidear233/workbuddy2api',
}
UPSTREAM_LABEL = 'dev.workbuddy.upstream-id'
_TAG_RE = re.compile(r'^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$')
_CONTAINER_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$')
_SERVICE_RE = re.compile(r'^[a-z0-9][a-z0-9_.-]{0,63}$')
_UPSTREAM_ID_RE = re.compile(r'^[0-9a-f]{64}$')
_ENV_LINE_RE = re.compile(
    r'^([ \t]*(?:export[ \t]+)?)([A-Za-z_][A-Za-z0-9_]*)([ \t]*=)[^\r\n]*(\r?\n)?$'
)
_PROXY_CRED_RE = re.compile(r'(?i)(https?|socks5h?|socks4)://[^/@\s]+@')


class UpdateError(RuntimeError):
    """A handled update failure with a user-readable message."""


def _now() -> int:
    return int(time.time())


def _redact(value: str) -> str:
    return _PROXY_CRED_RE.sub(r'\1://***@', str(value or ''))


def _chown(path: Path, uid: int, gid: int) -> None:
    if not hasattr(os, 'chown'):
        return
    try:
        os.chown(path, uid, gid)
    except (PermissionError, OSError):
        pass


def _run(args: list[str], *, timeout: int, cwd: Path | None = None,
         env: dict[str, str] | None = None) -> tuple[int, str]:
    """Run a command with a bounded timeout and captured output."""
    kwargs = {
        'cwd': str(cwd) if cwd else None,
        'env': env,
        'stdout': subprocess.PIPE,
        'stderr': subprocess.STDOUT,
        'text': True,
        'errors': 'replace',
    }
    if os.name != 'nt':
        kwargs['start_new_session'] = True
    try:
        proc = subprocess.Popen(args, **kwargs)
    except FileNotFoundError:
        return 127, f'命令不存在: {args[0]}'
    except Exception as exc:  # noqa: BLE001
        return 126, f'启动命令失败: {type(exc).__name__}: {exc}'
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            if hasattr(os, 'killpg'):
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass
        try:
            out, _ = proc.communicate(timeout=5)
        except Exception:  # noqa: BLE001
            out = ''
        return 124, f'命令超时（{timeout}s）\n{out or ""}'
    return proc.returncode, out or ''


def _tail_lines(text: str, limit: int = 30) -> list[str]:
    lines = [ln.strip() for ln in str(text or '').splitlines() if ln.strip()]
    return lines[-limit:]


def _log_output(rep: 'Reporter', text: str, limit: int = 30) -> None:
    for line in _tail_lines(text, limit):
        rep.log(_redact(line))


def _resolve_rel(base: Path, raw: object, label: str) -> Path:
    if not isinstance(raw, str) or not raw.strip():
        raise UpdateError(f'任务中的 {label} 为空')
    if raw.startswith(('/', '\\')) or '\\' in raw:
        raise UpdateError(f'任务中的 {label} 必须是项目内相对路径')
    parts = Path(raw).parts
    if any(part in ('', '.', '..') for part in parts):
        raise UpdateError(f'任务中的 {label} 包含非法路径')
    path = (base / raw).resolve()
    base_res = base.resolve()
    if path != base_res and base_res not in path.parents:
        raise UpdateError(f'任务中的 {label} 超出 Compose 项目目录')
    return path


def _validate_image(service: str, image: object) -> str:
    if not isinstance(image, str) or not image.strip():
        raise UpdateError(f'{service} 缺少目标镜像')
    image = image.strip()
    if any(ch.isspace() for ch in image) or image.startswith('-'):
        raise UpdateError(f'{service} 目标镜像格式非法')
    repo = SERVICE_REPOS[service]
    prefix = repo + ':'
    if not image.startswith(prefix):
        raise UpdateError(f'{service} 只能更新 fork ARMv7 镜像 {repo}')
    tag = image[len(prefix):]
    if not _TAG_RE.fullmatch(tag):
        raise UpdateError(f'{service} 目标镜像标签非法')
    return image


def validate_job(job: object) -> dict:
    """Validate and normalize the fixed-schema image update job."""
    if not isinstance(job, dict):
        raise UpdateError('更新任务不是 JSON 对象')
    if job.get('schema') != JOB_SCHEMA:
        raise UpdateError('更新任务版本不兼容')
    target = str(job.get('target') or '')
    if target not in ('manager', 'upstream', 'both'):
        raise UpdateError('更新目标非法')
    version = str(job.get('version') or '').strip()
    tag = str(job.get('tag') or '').strip()
    if not version or any(ch.isspace() for ch in version):
        raise UpdateError('目标版本为空或非法')
    if not tag or not _TAG_RE.fullmatch(tag):
        raise UpdateError('目标镜像标签非法')

    project = str(job.get('project') or '').strip()
    if not project or not _SERVICE_RE.fullmatch(project):
        raise UpdateError('Compose 项目名为空或非法')

    compose_files_raw = job.get('compose_files')
    if not isinstance(compose_files_raw, list) or not compose_files_raw:
        raise UpdateError('Compose 文件列表为空')
    compose_files = [str(x) for x in compose_files_raw]

    data_volume = str(job.get('data_volume') or '').strip()
    if not data_volume or not data_volume.startswith('/'):
        raise UpdateError('数据卷宿主机路径必须是绝对路径')
    manager_host_data_dir = str(job.get('manager_host_data_dir') or '').strip()
    if not manager_host_data_dir or not manager_host_data_dir.startswith('/'):
        raise UpdateError('管理端数据目录宿主机路径必须是绝对路径')
    upstream_host_dir = str(job.get('upstream_host_dir') or '').strip()
    if upstream_host_dir and not upstream_host_dir.startswith('/'):
        raise UpdateError('上游数据目录宿主机路径必须是绝对路径')

    expected = str(job.get('expected_upstream_id') or '').strip()
    if expected and not _UPSTREAM_ID_RE.fullmatch(expected):
        raise UpdateError('上游标识格式非法')

    services_raw = job.get('services')
    if not isinstance(services_raw, dict) or not services_raw:
        raise UpdateError('目标服务列表为空')
    expected_services = {
        'manager': {'workbuddy-manager'},
        'upstream': {'workbuddy2api'},
        'both': {'workbuddy-manager', 'workbuddy2api'},
    }[target]
    if set(services_raw) != expected_services:
        raise UpdateError('目标服务与更新目标不一致')

    services: dict[str, dict] = {}
    for name, spec in services_raw.items():
        if not isinstance(spec, dict):
            raise UpdateError(f'{name} 服务配置非法')
        container = str(spec.get('container') or '').strip()
        if not container or not _CONTAINER_RE.fullmatch(container):
            raise UpdateError(f'{name} 容器名非法')
        env_key = str(spec.get('env_key') or '')
        if env_key != SERVICE_ENV_KEYS[name]:
            raise UpdateError(f'{name} 环境变量名非法')
        image = _validate_image(name, spec.get('image'))
        services[name] = {'container': container, 'env_key': env_key, 'image': image}

    if target in ('upstream', 'both') and not upstream_host_dir:
        raise UpdateError('更新上游时必须提供其宿主机数据目录')

    return {
        'schema': JOB_SCHEMA,
        'target': target,
        'version': version,
        'tag': tag,
        'project': project,
        'compose_files': compose_files,
        'env_file': str(job.get('env_file') or '.env'),
        'data_volume': data_volume,
        'manager_host_data_dir': manager_host_data_dir,
        'upstream_host_dir': upstream_host_dir,
        'expected_upstream_id': expected,
        'services': services,
    }


def _set_env_values(text: str, updates: dict[str, str]) -> str:
    """Line-level replace of selected .env keys, preserving everything else."""
    lines = text.splitlines(keepends=True)
    seen: set[str] = set()
    for i, line in enumerate(lines):
        match = _ENV_LINE_RE.match(line)
        if not match:
            continue
        key = match.group(2)
        if key not in updates:
            continue
        newline = match.group(4) or ''
        lines[i] = f'{match.group(1)}{key}{match.group(3)}{updates[key]}{newline}'
        seen.add(key)
    missing = [key for key in updates if key not in seen]
    if missing:
        newline = '\r\n' if '\r\n' in text else '\n'
        if lines and not lines[-1].endswith(('\n', '\r')):
            lines[-1] += newline
        for key in missing:
            lines.append(f'{key}={updates[key]}{newline}')
    return ''.join(lines)


def _atomic_write_text(path: Path, text: str) -> None:
    original = None
    try:
        original = path.stat()
    except OSError:
        original = None
    fd, tmp_name = tempfile.mkstemp(prefix=f'.{path.name}.', suffix='.tmp', dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='') as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        if original is not None:
            try:
                os.chmod(tmp, original.st_mode & 0o777)
            except OSError:
                pass
            _chown(tmp, original.st_uid, original.st_gid)
        else:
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


class Reporter:
    """Writes the existing manager update-status.json/log contract."""

    def __init__(self, job: dict, data_dir: Path = DATA_DIR) -> None:
        self.data_dir = Path(data_dir)
        self.status_file = self.data_dir / STATUS_NAME
        self.log_file = self.data_dir / LOG_NAME
        self.start = time.time()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._finished = False
        self.state: dict = {
            'mode': 'image',
            'executor': 'image-helper',
            'running': True,
            'ok': None,
            'target': job['target'],
            'target_version': job['version'].lstrip('vV'),
            'tag': job['tag'],
            'step': '初始化镜像更新',
            'logs': [],
            'started_at': int(self.start),
            'finished_at': None,
            'duration': 0,
            'heartbeat_at': time.time(),
            'pid': None,
        }
        self._write_locked()

    def _write_locked(self) -> None:
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            text = json.dumps(self.state, ensure_ascii=False)
            original = None
            try:
                original = self.status_file.stat()
            except OSError:
                pass
            fd, tmp_name = tempfile.mkstemp(
                prefix=f'.{STATUS_NAME}.', suffix='.tmp', dir=str(self.data_dir))
            tmp = Path(tmp_name)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as fh:
                    fh.write(text)
                    fh.flush()
                try:
                    if original is not None:
                        os.chmod(tmp, original.st_mode & 0o777)
                        _chown(tmp, original.st_uid, original.st_gid)
                    else:
                        st = self.data_dir.stat()
                        os.chmod(tmp, 0o600)
                        _chown(tmp, st.st_uid, st.st_gid)
                except OSError:
                    pass
                os.replace(tmp, self.status_file)
            finally:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
        except Exception:  # noqa: BLE001
            pass

    def _append_log_locked(self, message: str) -> None:
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            line = f'[{time.strftime("%H:%M:%S")}] {message}\n'
            with open(self.log_file, 'a', encoding='utf-8') as fh:
                fh.write(line)
            try:
                st = self.data_dir.stat()
                _chown(self.log_file, st.st_uid, st.st_gid)
                os.chmod(self.log_file, 0o600)
            except (PermissionError, FileNotFoundError, OSError):
                pass
        except Exception:  # noqa: BLE001
            pass

    def log(self, message: str, level: str = 'info') -> None:
        message = _redact(message)
        with self._lock:
            self.state['logs'].append({'ts': _now(), 'level': level, 'text': message})
            if len(self.state['logs']) > 200:
                del self.state['logs'][:-200]
            self.state['heartbeat_at'] = time.time()
            self.state['duration'] = round(time.time() - self.start, 1)
            self._append_log_locked(message)
            self._write_locked()

    def step(self, message: str) -> None:
        with self._lock:
            self.state['step'] = message
        self.log(f'== {message} ==')

    def error(self, message: str) -> None:
        self.log(message, level='error')

    def _heartbeat_loop(self) -> None:
        while not self._stop.wait(2.5):
            with self._lock:
                if self._finished:
                    return
                self.state['heartbeat_at'] = time.time()
                self.state['duration'] = round(time.time() - self.start, 1)
                self._write_locked()

    def start_heartbeat(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._heartbeat_loop, daemon=True)
            self._thread.start()

    def finish(self, ok: bool, step: str) -> None:
        with self._lock:
            if self._finished:
                return
            self._finished = True
            self._stop.set()
            self.state.update(
                running=False,
                ok=bool(ok),
                step=step,
                finished_at=_now(),
                duration=round(time.time() - self.start, 1),
                heartbeat_at=time.time(),
            )
            self._append_log_locked(
                ('更新完成：' if ok else '更新失败：') + step)
            self._write_locked()
        if self._thread is not None:
            self._thread.join(timeout=3)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3)


def _container_info(name: str) -> dict:
    code, out = _run(['docker', 'inspect', name], timeout=30)
    if code != 0:
        raise UpdateError(f'无法读取容器 {name}（exit {code}）')
    try:
        items = json.loads(out)
        if not isinstance(items, list) or not items or not isinstance(items[0], dict):
            raise ValueError
        return items[0]
    except Exception as exc:  # noqa: BLE001
        raise UpdateError(f'容器 {name} 的检查结果无法解析') from exc


def _image_info(ref: str) -> dict:
    code, out = _run(['docker', 'image', 'inspect', ref], timeout=30)
    if code != 0:
        raise UpdateError(f'无法读取镜像 {ref}（exit {code}）')
    try:
        items = json.loads(out)
        if not isinstance(items, list) or not items or not isinstance(items[0], dict):
            raise ValueError
        return items[0]
    except Exception as exc:  # noqa: BLE001
        raise UpdateError(f'镜像 {ref} 的检查结果无法解析') from exc


def _image_id(info: dict) -> str:
    value = str(info.get('Id') or '')
    if not value:
        raise UpdateError('镜像缺少 Id')
    return value


def _image_labels(info: dict) -> dict:
    cfg = info.get('Config') if isinstance(info.get('Config'), dict) else {}
    labels = cfg.get('Labels') if isinstance(cfg.get('Labels'), dict) else {}
    return labels


def _check_platform(info: dict, ref: str) -> None:
    os_name = str(info.get('Os') or '').lower()
    arch = str(info.get('Architecture') or '').lower()
    variant = str(info.get('Variant') or '').lower()
    if os_name != 'linux' or arch != 'arm' or variant not in ('v7', '7'):
        got = f'{os_name}/{arch}/{variant}'.strip('/')
        raise UpdateError(f'镜像 {ref} 不是 linux/arm/v7（实际 {got or "未知"}）')


def _container_image_ref(info: dict) -> str:
    cfg = info.get('Config') if isinstance(info.get('Config'), dict) else {}
    ref = str(cfg.get('Image') or '').strip()
    if not ref or any(ch.isspace() for ch in ref) or ref.startswith('-'):
        raise UpdateError('当前容器镜像引用缺失或非法')
    return ref


def _bind_paths(mounts: object, dest: str) -> list[str]:
    sources: list[str] = []
    if not isinstance(mounts, list):
        return sources
    for mount in mounts:
        if not isinstance(mount, dict):
            continue
        if str(mount.get('Type') or '').lower() not in ('bind', ''):
            continue
        if str(mount.get('Destination') or '') != dest:
            continue
        source = str(mount.get('Source') or '')
        if source.startswith('/'):
            sources.append(source)
    return sources


def _verify_persistent_mounts(job: dict, previous: dict[str, dict]) -> None:
    for service, spec in job['services'].items():
        container = spec['container']
        info = previous[service]['container_info']
        mounts = info.get('Mounts')
        if service == 'workbuddy-manager':
            sources = _bind_paths(mounts, '/opt/workbuddy')
            if job['data_volume'] not in sources:
                raise UpdateError(
                    '管理端未把 WB_DATA_VOLUME 持久化挂载到 /opt/workbuddy，已拒绝重建')
        elif service == 'workbuddy2api':
            sources = _bind_paths(mounts, '/conf')
            if job['upstream_host_dir'] not in sources:
                raise UpdateError('上游未把数据目录持久化挂载到 /conf，已拒绝重建')
        _ = container


def _verify_image_labels(job: dict, new_infos: dict[str, dict]) -> None:
    expected = job.get('expected_upstream_id') or ''
    labels: dict[str, str] = {}
    for service, info in new_infos.items():
        label = str(_image_labels(info).get(UPSTREAM_LABEL) or '')
        if not label:
            raise UpdateError(f'{service} 镜像缺少 {UPSTREAM_LABEL} 标签')
        labels[service] = label
    if expected:
        for service, label in labels.items():
            if label != expected:
                raise UpdateError(
                    f'{service} 镜像的上游标识与发布说明不一致，已拒绝更新')
    else:
        if len(set(labels.values())) != 1:
            raise UpdateError('本次更新的镜像上游标识不一致，已拒绝更新')


def _compose_env(job: dict, image_overrides: dict[str, str]) -> dict[str, str]:
    env = dict(os.environ)
    env['WB_DATA_VOLUME'] = job['data_volume']
    env['COMPOSE_PROJECT_NAME'] = job['project']
    for service, spec in job['services'].items():
        env[spec['env_key']] = image_overrides.get(service, spec['image'])
    return env


def _compose_args(job: dict) -> list[str]:
    base = COMPOSE_DIR.resolve()
    env_path = _resolve_rel(base, job['env_file'], '.env 文件')
    if not env_path.is_file():
        raise UpdateError(f'未找到 Compose 环境文件 {env_path.name}')
    args = [
        'docker', 'compose',
        '--project-name', job['project'],
        '--project-directory', str(base),
    ]
    for raw in job['compose_files']:
        path = _resolve_rel(base, raw, 'Compose 文件')
        if not path.is_file():
            raise UpdateError(f'未找到 Compose 文件 {path.name}')
        args.extend(['-f', str(path)])
    args.extend(['--env-file', str(env_path)])
    return args


def _compose_up(job: dict, image_overrides: dict[str, str], rep: Reporter, *,
                timeout: int = 1200) -> None:
    args = _compose_args(job)
    args.extend(['up', '-d', '--no-build', '--force-recreate'])
    if job['target'] != 'both':
        args.append('--no-deps')
    args.extend(job['services'].keys())
    env = _compose_env(job, image_overrides)
    code, out = _run(args, timeout=timeout, cwd=COMPOSE_DIR, env=env)
    _log_output(rep, out)
    if code != 0:
        raise UpdateError(f'docker compose up 失败（exit {code}）')


def _container_health_ok(info: dict, expected_image_id: str) -> bool:
    if str(info.get('Image') or '') != expected_image_id:
        return False
    state = info.get('State') if isinstance(info.get('State'), dict) else {}
    if not state.get('Running'):
        return False
    health = state.get('Health')
    if isinstance(health, dict) and health.get('Status'):
        return str(health.get('Status')).lower() == 'healthy'
    return str(state.get('Status') or '').lower() == 'running'


def _wait_healthy(job: dict, expected_ids: dict[str, str], *, timeout: int = 900,
                  interval: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    pending = set(job['services'])
    last_status: dict[str, str] = {}
    while time.monotonic() < deadline:
        for service in list(pending):
            container = job['services'][service]['container']
            code, out = _run(['docker', 'inspect', container], timeout=30)
            if code != 0:
                last_status[service] = '容器暂时不可读取'
                continue
            try:
                items = json.loads(out)
                info = items[0]
            except Exception:  # noqa: BLE001
                last_status[service] = '检查结果无法解析'
                continue
            if _container_health_ok(info, expected_ids[service]):
                pending.remove(service)
            else:
                state = info.get('State') if isinstance(info.get('State'), dict) else {}
                health = state.get('Health') if isinstance(state.get('Health'), dict) else {}
                last_status[service] = str(
                    health.get('Status') or state.get('Status') or '启动中')
        if not pending:
            return
        time.sleep(interval)
    detail = '、'.join(f'{name}={last_status.get(name, "超时")}' for name in sorted(pending))
    raise UpdateError(f'容器未在 {timeout}s 内恢复健康（{detail}）')


def _previous_snapshot(job: dict, rep: Reporter) -> dict[str, dict]:
    previous: dict[str, dict] = {}
    for service, spec in job['services'].items():
        info = _container_info(spec['container'])
        ref = _container_image_ref(info)
        image_id = str(info.get('Image') or '')
        if not image_id:
            raise UpdateError(f'{spec["container"]} 缺少当前镜像 ID')
        previous[service] = {
            'container_info': info,
            'image': ref,
            'image_id': image_id,
        }
    _verify_persistent_mounts(job, previous)
    return previous


def _pull_and_verify(job: dict, rep: Reporter) -> tuple[dict[str, dict], dict[str, str]]:
    infos: dict[str, dict] = {}
    ids: dict[str, str] = {}
    for service, spec in job['services'].items():
        ref = spec['image']
        rep.step(f'拉取 {ref}')
        code, out = _run(['docker', 'pull', ref], timeout=1200)
        _log_output(rep, out)
        if code != 0:
            raise UpdateError(f'拉取镜像 {ref} 失败（exit {code}）')
        info = _image_info(ref)
        _check_platform(info, ref)
        infos[service] = info
        ids[service] = _image_id(info)
    _verify_image_labels(job, infos)
    return infos, ids


def _update_env_file(job: dict, image_values: dict[str, str]) -> Path:
    base = COMPOSE_DIR.resolve()
    env_path = _resolve_rel(base, job['env_file'], '.env 文件')
    if not env_path.is_file():
        raise UpdateError(f'未找到 Compose 环境文件 {env_path.name}')
    with open(env_path, 'r', encoding='utf-8', newline='') as fh:
        old_text = fh.read()
    updates = {
        job['services'][service]['env_key']: image_values[service]
        for service in job['services']
    }
    new_text = _set_env_values(old_text, updates)
    if new_text != old_text:
        _atomic_write_text(env_path, new_text)
    return env_path


def _rollback(job: dict, previous: dict[str, dict], rep: Reporter) -> bool:
    old_images = {service: previous[service]['image'] for service in job['services']}
    old_ids = {service: previous[service]['image_id'] for service in job['services']}
    try:
        _update_env_file(job, old_images)
        rep.log('已恢复 Compose 环境文件中的旧镜像标签')
        _compose_up(job, old_images, rep)
        _wait_healthy(job, old_ids)
        return True
    except Exception as exc:  # noqa: BLE001
        rep.error(f'回滚未完成：{_redact(str(exc))}')
        return False


def run_job(job: dict, rep: Reporter) -> int:
    rep.start_heartbeat()
    env_changed = False
    compose_started = False
    previous: dict[str, dict] = {}
    new_ids: dict[str, str] = {}
    try:
        rep.step('检查 Docker/Compose 环境')
        code, out = _run(['docker', 'info'], timeout=30)
        if code != 0:
            _log_output(rep, out, 10)
            raise UpdateError('无法连接 Docker daemon')
        code, out = _run(['docker', 'compose', 'version'], timeout=30)
        if code != 0:
            _log_output(rep, out, 10)
            raise UpdateError('镜像内未找到可用的 Docker Compose v2')
        _log_output(rep, out, 3)

        rep.step('检查当前容器和持久化挂载')
        previous = _previous_snapshot(job, rep)

        rep.step('拉取并校验预编译镜像')
        new_infos, new_ids = _pull_and_verify(job, rep)
        for service, info in new_infos.items():
            rep.log(f'{service}: {job["services"][service]["image"]} '
                    f'platform=linux/arm/v7 id={_image_id(info)[:19]}')

        rep.step('更新 Compose 配置')
        _update_env_file(job, {s: job['services'][s]['image'] for s in job['services']})
        env_changed = True

        rep.step('重建目标容器（--no-build）')
        compose_started = True
        _compose_up(job, {s: job['services'][s]['image'] for s in job['services']}, rep)

        rep.step('等待容器恢复健康')
        _wait_healthy(job, new_ids)
        rep.finish(True, f'已更新到 {job["version"]}，目标服务已恢复健康')
        return 0
    except Exception as exc:  # noqa: BLE001
        message = _redact(str(exc) or type(exc).__name__)
        rep.error(message)
        if env_changed or compose_started:
            rep.step('更新失败，回滚到旧镜像')
            ok = _rollback(job, previous, rep)
            if ok:
                rep.finish(False, f'更新失败，已回滚到旧镜像：{message}')
            else:
                rep.finish(False, f'更新失败且回滚未确认，请检查容器：{message}')
        else:
            rep.finish(False, f'更新失败（未改动运行中的服务）：{message}')
        return 1
    finally:
        rep.stop()


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 1:
        print('usage: image_update_helper.py <job.json>', file=sys.stderr)
        return 2
    job_path = Path(argv[0])
    try:
        raw = json.loads(job_path.read_text(encoding='utf-8'))
        job = validate_job(raw)
    except Exception as exc:  # noqa: BLE001
        print(f'image update job invalid: {type(exc).__name__}: {exc}', file=sys.stderr)
        return 2
    rep = Reporter(job)
    return run_job(job, rep)


if __name__ == '__main__':
    raise SystemExit(main())
