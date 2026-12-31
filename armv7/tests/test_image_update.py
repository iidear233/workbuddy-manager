#!/usr/bin/env python3
"""Unit tests for the fork's ARMv7 prebuilt-image update logic."""
from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve()
ARMV7 = HERE.parents[1]


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


helper = _load('wb_image_update_helper_test', ARMV7 / 'image_update_helper.py')
manager = _load('wb_image_update_test', ARMV7 / 'image_update.py')


def _container_info(name: str, image: str, image_id: str, mounts: list[dict],
                    healthy: bool = True) -> dict:
    return {
        'Name': '/' + name,
        'Image': image_id,
        'Config': {'Image': image, 'Labels': {}},
        'State': {
            'Running': True,
            'Status': 'running',
            'Health': {'Status': 'healthy' if healthy else 'unhealthy'},
        },
        'Mounts': mounts,
    }


def _image_info(image_id: str, label: str = 'a' * 64,
                variant: str = 'v7') -> dict:
    return {
        'Id': image_id,
        'Os': 'linux',
        'Architecture': 'arm',
        'Variant': variant,
        'Config': {'Labels': {'dev.workbuddy.upstream-id': label}},
    }


class HelperPureTests(unittest.TestCase):
    def test_set_env_values_preserves_comments_and_crlf(self):
        original = (
            '# comment\r\n'
            'WB_DATA_VOLUME=/opt/workbuddy\r\n'
            'WB_MANAGER_IMAGE=old:manager\r\n'
            'WB_UPSTREAM_IMAGE=old:upstream\r\n'
            'OTHER=keep\r\n'
        )
        got = helper._set_env_values(
            original,
            {'WB_MANAGER_IMAGE': 'new:manager', 'WB_NEW_KEY': 'x'},
        )
        self.assertIn('# comment\r\n', got)
        self.assertIn('WB_DATA_VOLUME=/opt/workbuddy\r\n', got)
        self.assertIn('WB_MANAGER_IMAGE=new:manager\r\n', got)
        self.assertIn('WB_UPSTREAM_IMAGE=old:upstream\r\n', got)
        self.assertTrue(got.endswith('WB_NEW_KEY=x\r\n'))

    def test_validate_job_rejects_bad_repo_and_paths(self):
        base = {
            'schema': 1,
            'target': 'both',
            'version': 'v2.19.5',
            'tag': '2.19.5-armv7',
            'project': 'workbuddy-armv7',
            'compose_files': ['docker-compose.full.yml'],
            'env_file': '.env',
            'data_volume': '/opt/workbuddy',
            'manager_host_data_dir': '/opt/workbuddy/manager',
            'upstream_host_dir': '/opt/workbuddy/workbuddy2api',
            'expected_upstream_id': 'a' * 64,
            'services': {
                'workbuddy-manager': {
                    'container': 'workbuddy-manager',
                    'env_key': 'WB_MANAGER_IMAGE',
                    'image': 'ghcr.io/iidear233/workbuddy-manager:2.19.5-armv7',
                },
                'workbuddy2api': {
                    'container': 'workbuddy2api',
                    'env_key': 'WB_UPSTREAM_IMAGE',
                    'image': 'ghcr.io/iidear233/workbuddy2api:2.19.5-armv7',
                },
            },
        }
        ok = helper.validate_job(base)
        self.assertEqual(set(ok['services']), {'workbuddy-manager', 'workbuddy2api'})

        bad_repo = json.loads(json.dumps(base))
        bad_repo['services']['workbuddy-manager']['image'] = 'evil/manager:x'
        with self.assertRaises(helper.UpdateError):
            helper.validate_job(bad_repo)

        bad_target = json.loads(json.dumps(base))
        bad_target['target'] = 'manager'
        with self.assertRaises(helper.UpdateError):
            helper.validate_job(bad_target)

        bad_id = json.loads(json.dumps(base))
        bad_id['expected_upstream_id'] = 'not-a-hash'
        with self.assertRaises(helper.UpdateError):
            helper.validate_job(bad_id)

    def test_health_requires_expected_image_and_healthy_state(self):
        info = _container_info('workbuddy-manager', 'ref', 'sha256:new',
                               [], healthy=True)
        self.assertTrue(helper._container_health_ok(info, 'sha256:new'))
        self.assertFalse(helper._container_health_ok(info, 'sha256:old'))
        info['State']['Health']['Status'] = 'starting'
        self.assertFalse(helper._container_health_ok(info, 'sha256:new'))

    def test_compose_args_include_project_files_and_no_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / 'docker-compose.full.yml').write_text('services: {}\n',
                                                           encoding='utf-8')
            (base / '.env').write_text('A=1\n', encoding='utf-8')
            job = {
                'project': 'workbuddy-armv7',
                'compose_files': ['docker-compose.full.yml'],
                'env_file': '.env',
                'services': {'workbuddy-manager': {}},
            }
            with mock.patch.object(helper, 'COMPOSE_DIR', base):
                args = helper._compose_args(job)
            self.assertIn('--project-name', args)
            self.assertIn('workbuddy-armv7', args)
            self.assertIn('--env-file', args)
            self.assertTrue(any(a.endswith('docker-compose.full.yml') for a in args))

    def test_job_env_keys_update_target_only(self):
        text = 'WB_MANAGER_IMAGE=old-m\nWB_UPSTREAM_IMAGE=old-u\nKEEP=1\n'
        got = helper._set_env_values(text, {'WB_MANAGER_IMAGE': 'new-m'})
        self.assertIn('WB_MANAGER_IMAGE=new-m', got)
        self.assertIn('WB_UPSTREAM_IMAGE=old-u', got)
        self.assertIn('KEEP=1', got)


class ManagerPureTests(unittest.TestCase):
    def test_parse_repo_and_release_tag(self):
        self.assertEqual(manager.parse_image_repo(
            'ghcr.io/iidear233/workbuddy-manager:2.19.4-armv7'),
            'ghcr.io/iidear233/workbuddy-manager')
        self.assertEqual(manager.parse_image_repo(
            'ghcr.io/iidear233/workbuddy-manager@sha256:abc'),
            'ghcr.io/iidear233/workbuddy-manager')
        self.assertEqual(manager.parse_image_repo('sha256:abc'), '')
        self.assertEqual(manager.image_tag_for_release('v2.19.5'),
                         ('v2.19.5', '2.19.5-armv7'))
        with self.assertRaises(ValueError):
            manager.image_tag_for_release('not-a-version')

    def test_compose_metadata_from_labels(self):
        info = {'Config': {'Labels': {
            'com.docker.compose.project': 'workbuddy-armv7',
            'com.docker.compose.project.working_dir': '/opt/workbuddy-armv7',
            'com.docker.compose.project.config_files': 'docker-compose.full.yml',
            'com.docker.compose.service': 'workbuddy-manager',
        }}}
        meta = manager._compose_metadata(info)
        self.assertEqual(meta['project'], 'workbuddy-armv7')
        self.assertEqual(meta['working_dir'], '/opt/workbuddy-armv7')
        self.assertEqual(meta['compose_files'], ['docker-compose.full.yml'])

    def test_mount_host_paths(self):
        mounts = [
            {'Type': 'bind', 'Source': '/opt/workbuddy', 'Destination': '/opt/workbuddy'},
            {'Type': 'bind', 'Source': '/opt/workbuddy/workbuddy2api',
             'Destination': '/conf'},
        ]
        self.assertEqual(manager._mount_host_path(mounts, '/opt/workbuddy/manager'),
                         '/opt/workbuddy/manager')
        self.assertEqual(manager._mount_host_path(mounts, '/opt/workbuddy/workbuddy2api/auths'),
                         '/opt/workbuddy/workbuddy2api/auths')
        self.assertEqual(manager._mount_host_path(mounts, '/conf/config.json'),
                         '/opt/workbuddy/workbuddy2api/config.json')

    def test_build_job_both(self):
        self_info = {
            'Name': '/workbuddy-manager',
            'Config': {'Image': 'ghcr.io/iidear233/workbuddy-manager:2.19.4-armv7',
                       'Labels': {
                           'com.docker.compose.service': 'workbuddy-manager',
                           'com.docker.compose.project': 'workbuddy-armv7',
                           'com.docker.compose.project.working_dir': '/opt/workbuddy-armv7',
                           'com.docker.compose.project.config_files': 'docker-compose.full.yml',
                       }},
            'Mounts': [
                {'Type': 'bind', 'Source': '/opt/workbuddy', 'Destination': '/opt/workbuddy'},
            ],
        }
        up_info = {
            'Name': '/workbuddy2api',
            'Config': {'Image': 'ghcr.io/iidear233/workbuddy2api:2.19.4-armv7'},
            'Mounts': [
                {'Type': 'bind', 'Source': '/opt/workbuddy/workbuddy2api',
                 'Destination': '/conf'},
            ],
        }
        compose = manager._compose_metadata(self_info)
        job = manager._jobs_build(
            'both', 'v2.19.5', '2.19.5-armv7', 'b' * 64,
            'workbuddy-manager', self_info, compose,
            'workbuddy2api', up_info,
        )
        self.assertEqual(job['data_volume'], '/opt/workbuddy')
        self.assertEqual(job['manager_host_data_dir'], '/opt/workbuddy/manager')
        self.assertEqual(job['upstream_host_dir'], '/opt/workbuddy/workbuddy2api')
        self.assertEqual(job['services']['workbuddy-manager']['image'],
                         'ghcr.io/iidear233/workbuddy-manager:2.19.5-armv7')
        self.assertEqual(job['services']['workbuddy2api']['image'],
                         'ghcr.io/iidear233/workbuddy2api:2.19.5-armv7')
        self.assertEqual(job['expected_upstream_id'], 'b' * 64)

    def test_apply_status_uses_heartbeat_not_pid(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            now = time.time()
            data = {
                'mode': 'image', 'executor': 'image-helper',
                'running': True, 'ok': None, 'target': 'both',
                'step': 'waiting', 'logs': [], 'heartbeat_at': now,
                'started_at': int(now), 'finished_at': None, 'duration': 0,
            }
            (d / 'update-status.json').write_text(json.dumps(data), encoding='utf-8')
            status = {'running': False, 'ok': False, 'step': '更新进程异常中断'}
            with mock.patch.object(manager, '_data_dir', return_value=d):
                manager.apply_status(status)
            self.assertTrue(status['running'])
            self.assertIsNone(status['ok'])
            self.assertEqual(status['step'], 'waiting')

            data.update(running=False, ok=True, step='done')
            (d / 'update-status.json').write_text(json.dumps(data), encoding='utf-8')
            status = {'running': False, 'ok': None, 'step': ''}
            with mock.patch.object(manager, '_data_dir', return_value=d):
                manager.apply_status(status)
            self.assertFalse(status['running'])
            self.assertTrue(status['ok'])
            self.assertEqual(status['step'], 'done')


class HelperRunTests(unittest.TestCase):
    def _make_job(self, tmp: Path) -> tuple[Path, dict]:
        compose = tmp / 'compose'
        compose.mkdir()
        (compose / 'docker-compose.full.yml').write_text('services: {}\n', encoding='utf-8')
        (compose / '.env').write_text(
            'WB_DATA_VOLUME=/opt/workbuddy\n'
            'WB_MANAGER_IMAGE=ghcr.io/iidear233/workbuddy-manager:2.19.4-armv7\n'
            'WB_UPSTREAM_IMAGE=ghcr.io/iidear233/workbuddy2api:2.19.4-armv7\n',
            encoding='utf-8')
        job = helper.validate_job({
            'schema': 1,
            'target': 'both',
            'version': 'v2.19.5',
            'tag': '2.19.5-armv7',
            'project': 'workbuddy-armv7',
            'compose_files': ['docker-compose.full.yml'],
            'env_file': '.env',
            'data_volume': '/opt/workbuddy',
            'manager_host_data_dir': '/opt/workbuddy/manager',
            'upstream_host_dir': '/opt/workbuddy/workbuddy2api',
            'expected_upstream_id': 'a' * 64,
            'services': {
                'workbuddy-manager': {
                    'container': 'workbuddy-manager',
                    'env_key': 'WB_MANAGER_IMAGE',
                    'image': 'ghcr.io/iidear233/workbuddy-manager:2.19.5-armv7',
                },
                'workbuddy2api': {
                    'container': 'workbuddy2api',
                    'env_key': 'WB_UPSTREAM_IMAGE',
                    'image': 'ghcr.io/iidear233/workbuddy2api:2.19.5-armv7',
                },
            },
        })
        return compose, job

    def test_run_job_pulls_recreates_and_updates_env(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as data_tmp:
            base = Path(tmp)
            compose, job = self._make_job(base)
            data_dir = Path(data_tmp)
            old_m = 'ghcr.io/iidear233/workbuddy-manager:2.19.4-armv7'
            old_u = 'ghcr.io/iidear233/workbuddy2api:2.19.4-armv7'
            new_m = job['services']['workbuddy-manager']['image']
            new_u = job['services']['workbuddy2api']['image']
            ids = {'m_old': 'sha256:' + '1' * 64, 'u_old': 'sha256:' + '2' * 64,
                   'm_new': 'sha256:' + '3' * 64, 'u_new': 'sha256:' + '4' * 64}
            ref_to_id = {old_m: ids['m_old'], old_u: ids['u_old'],
                         new_m: ids['m_new'], new_u: ids['u_new']}
            state = {'manager': old_m, 'upstream': old_u}
            calls: list[list[str]] = []

            def fake_run(args, *, timeout, cwd=None, env=None):
                calls.append(list(args))
                if args[:2] == ['docker', 'info']:
                    return 0, ''
                if args[:3] == ['docker', 'compose', 'version']:
                    return 0, 'Docker Compose version v5.8.1'
                if args[:2] == ['docker', 'inspect'] and len(args) == 3:
                    name = args[2]
                    if name == 'workbuddy-manager':
                        return 0, json.dumps([_container_info(
                            name, state['manager'], ref_to_id[state['manager']], [
                                {'Type': 'bind', 'Source': '/opt/workbuddy',
                                 'Destination': '/opt/workbuddy'},
                            ])])
                    if name == 'workbuddy2api':
                        return 0, json.dumps([_container_info(
                            name, state['upstream'], ref_to_id[state['upstream']], [
                                {'Type': 'bind', 'Source': '/opt/workbuddy/workbuddy2api',
                                 'Destination': '/conf'},
                            ])])
                if args[:3] == ['docker', 'image', 'inspect']:
                    ref = args[3]
                    if ref == new_m:
                        return 0, json.dumps([_image_info(ids['m_new'])])
                    if ref == new_u:
                        return 0, json.dumps([_image_info(ids['u_new'])])
                if args[:2] == ['docker', 'pull']:
                    return 0, 'pulled'
                if args[0] == 'docker' and 'compose' in args and 'up' in args:
                    env = env or {}
                    if 'WB_MANAGER_IMAGE' in env:
                        state['manager'] = env['WB_MANAGER_IMAGE']
                    if 'WB_UPSTREAM_IMAGE' in env:
                        state['upstream'] = env['WB_UPSTREAM_IMAGE']
                    return 0, 'compose started'
                return 1, 'unexpected ' + ' '.join(args)

            rep = helper.Reporter(job, data_dir=data_dir)
            with mock.patch.object(helper, 'COMPOSE_DIR', compose), \
                    mock.patch.object(helper, '_run', side_effect=fake_run):
                rc = helper.run_job(job, rep)
            self.assertEqual(rc, 0)
            env_text = (compose / '.env').read_text(encoding='utf-8')
            self.assertIn(f'WB_MANAGER_IMAGE={new_m}', env_text)
            self.assertIn(f'WB_UPSTREAM_IMAGE={new_u}', env_text)
            status = json.loads((data_dir / 'update-status.json').read_text(encoding='utf-8'))
            self.assertFalse(status['running'])
            self.assertTrue(status['ok'])
            compose_cmds = [c for c in calls if 'compose' in c and 'up' in c]
            self.assertEqual(len(compose_cmds), 1)
            self.assertIn('--no-build', compose_cmds[0])
            self.assertIn('--force-recreate', compose_cmds[0])
            self.assertIn('workbuddy-manager', compose_cmds[0])
            self.assertIn('workbuddy2api', compose_cmds[0])

    def test_run_job_failure_after_env_update_rolls_back(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as data_tmp:
            base = Path(tmp)
            compose, job = self._make_job(base)
            data_dir = Path(data_tmp)
            old_m = 'ghcr.io/iidear233/workbuddy-manager:2.19.4-armv7'
            old_u = 'ghcr.io/iidear233/workbuddy2api:2.19.4-armv7'
            new_m = job['services']['workbuddy-manager']['image']
            new_u = job['services']['workbuddy2api']['image']
            ids = {'m_old': 'sha256:' + '1' * 64, 'u_old': 'sha256:' + '2' * 64,
                   'm_new': 'sha256:' + '3' * 64, 'u_new': 'sha256:' + '4' * 64}
            ref_to_id = {old_m: ids['m_old'], old_u: ids['u_old'],
                         new_m: ids['m_new'], new_u: ids['u_new']}
            state = {'manager': old_m, 'upstream': old_u}
            compose_count = {'n': 0}

            def fake_run(args, *, timeout, cwd=None, env=None):
                if args[:2] == ['docker', 'info']:
                    return 0, ''
                if args[:3] == ['docker', 'compose', 'version']:
                    return 0, 'Compose'
                if args[:2] == ['docker', 'inspect'] and len(args) == 3:
                    name = args[2]
                    if name == 'workbuddy-manager':
                        return 0, json.dumps([_container_info(
                            name, state['manager'], ref_to_id[state['manager']], [
                                {'Type': 'bind', 'Source': '/opt/workbuddy',
                                 'Destination': '/opt/workbuddy'}])])
                    if name == 'workbuddy2api':
                        return 0, json.dumps([_container_info(
                            name, state['upstream'], ref_to_id[state['upstream']], [
                                {'Type': 'bind', 'Source': '/opt/workbuddy/workbuddy2api',
                                 'Destination': '/conf'}])])
                if args[:3] == ['docker', 'image', 'inspect']:
                    ref = args[3]
                    return 0, json.dumps([_image_info(
                        ids['m_new'] if ref == new_m else ids['u_new'])])
                if args[:2] == ['docker', 'pull']:
                    return 0, 'pulled'
                if args[0] == 'docker' and 'compose' in args and 'up' in args:
                    compose_count['n'] += 1
                    env = env or {}
                    state['manager'] = env.get('WB_MANAGER_IMAGE', state['manager'])
                    state['upstream'] = env.get('WB_UPSTREAM_IMAGE', state['upstream'])
                    return 0, 'compose started'
                return 1, 'unexpected'

            def fake_wait(job, ids_map, **kwargs):
                if ids_map.get('workbuddy-manager') == ids['m_new']:
                    raise helper.UpdateError('unhealthy')
                return None

            rep = helper.Reporter(job, data_dir=data_dir)
            with mock.patch.object(helper, 'COMPOSE_DIR', compose), \
                    mock.patch.object(helper, '_run', side_effect=fake_run), \
                    mock.patch.object(helper, '_wait_healthy', side_effect=fake_wait):
                rc = helper.run_job(job, rep)
            self.assertEqual(rc, 1)
            self.assertEqual(compose_count['n'], 2)
            env_text = (compose / '.env').read_text(encoding='utf-8')
            self.assertIn(f'WB_MANAGER_IMAGE={old_m}', env_text)
            self.assertIn(f'WB_UPSTREAM_IMAGE={old_u}', env_text)
            status = json.loads((data_dir / 'update-status.json').read_text(encoding='utf-8'))
            self.assertFalse(status['running'])
            self.assertFalse(status['ok'])


if __name__ == '__main__':
    unittest.main()
