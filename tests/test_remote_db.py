import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from gui import remote_db


class _FakeQuerySet:
    def __init__(self, store, key=None):
        self._store = store
        self._key = key

    def first(self):
        if self._key in self._store:
            return SimpleNamespace(key=self._key, value=self._store[self._key])
        return None


class _FakeObjects:
    def __init__(self, store):
        self._store = store

    def filter(self, key=None):
        return _FakeQuerySet(self._store, key=key)

    def get_or_create(self, key, defaults=None):
        if key in self._store:
            return SimpleNamespace(key=key, value=self._store[key]), False
        val = str((defaults or {}).get('value', ''))
        self._store[key] = val
        return SimpleNamespace(key=key, value=val), True

    def create(self, key, value):
        self._store[key] = str(value)
        return SimpleNamespace(key=key, value=str(value))

    def update_or_create(self, key, defaults=None):
        val = str((defaults or {}).get('value', ''))
        existed = key in self._store
        self._store[key] = val
        return SimpleNamespace(key=key, value=val), not existed


class _FakeLocalSettings:
    def __init__(self, initial=None):
        self.store = dict(initial or {})
        self.objects = _FakeObjects(self.store)


class TestRemoteDbPushAuthAndValidation(unittest.TestCase):
    def setUp(self):
        remote_db.clear_ssh_cache()

    def test_token_loading_precedence_and_min_length(self):
        with tempfile.TemporaryDirectory() as tmp:
            cred_token = 'c' * 32
            file_token = 'f' * 32
            env_token = 'e' * 32

            cred_path = os.path.join(tmp, 'remote_db_push_token')
            with open(cred_path, 'w', encoding='utf-8') as f:
                f.write(cred_token + '\n')
            os.chmod(cred_path, 0o600)

            token_file = os.path.join(tmp, 'push.token')
            with open(token_file, 'w', encoding='utf-8') as f:
                f.write(file_token + '\n')
            os.chmod(token_file, 0o600)

            # 1. CREDENTIALS_DIRECTORY wins
            with patch.dict(os.environ, {
                'CREDENTIALS_DIRECTORY': tmp,
                'LNDG_REMOTE_DB_PUSH_TOKEN_FILE': token_file,
                'LNDG_REMOTE_DB_PUSH_TOKEN': env_token,
            }, clear=False):
                self.assertEqual(remote_db.get_remote_db_push_token(), cred_token)

            # 2. Token file wins over inline env var
            with patch.dict(os.environ, {
                'CREDENTIALS_DIRECTORY': '',
                'LNDG_REMOTE_DB_PUSH_TOKEN_FILE': token_file,
                'LNDG_REMOTE_DB_PUSH_TOKEN': env_token,
            }, clear=False):
                self.assertEqual(remote_db.get_remote_db_push_token(), file_token)

            # 3. Inline env var fallback
            with patch.dict(os.environ, {
                'CREDENTIALS_DIRECTORY': '',
                'LNDG_REMOTE_DB_PUSH_TOKEN_FILE': '',
                'LNDG_REMOTE_DB_PUSH_TOKEN': env_token,
            }, clear=False):
                self.assertEqual(remote_db.get_remote_db_push_token(), env_token)

            # 4. Short token rejected (fail closed)
            with patch.dict(os.environ, {
                'CREDENTIALS_DIRECTORY': '',
                'LNDG_REMOTE_DB_PUSH_TOKEN_FILE': '',
                'LNDG_REMOTE_DB_PUSH_TOKEN': 'too-short',
            }, clear=False):
                self.assertIsNone(remote_db.get_remote_db_push_token())

            # 5. Unset fails closed
            with patch.dict(os.environ, {
                'CREDENTIALS_DIRECTORY': '',
                'LNDG_REMOTE_DB_PUSH_TOKEN_FILE': '',
                'LNDG_REMOTE_DB_PUSH_TOKEN': '',
            }, clear=False):
                self.assertIsNone(remote_db.get_remote_db_push_token())

    def test_verify_push_token_constant_time(self):
        tok = 'a' * 32
        self.assertTrue(remote_db.verify_push_token(f'Bearer {tok}', tok))
        self.assertTrue(remote_db.verify_push_token(f'bearer {tok}', tok))
        self.assertFalse(remote_db.verify_push_token(f'Basic {tok}', tok))
        self.assertFalse(remote_db.verify_push_token(f'Bearer {"b" * 32}', tok))
        self.assertFalse(remote_db.verify_push_token('', tok))
        self.assertFalse(remote_db.verify_push_token(f'Bearer {tok}', None))
        self.assertFalse(remote_db.verify_push_token(f'Bearer {tok} extra', tok))

    def test_parse_size_bytes_validation(self):
        self.assertEqual(remote_db.parse_size_bytes({'size_bytes': 0}), 0)
        self.assertEqual(remote_db.parse_size_bytes({'size_bytes': 11270643712}), 11270643712)
        for bad in (
            {},
            {'size_bytes': True},
            {'size_bytes': False},
            {'size_bytes': -1},
            {'size_bytes': 12.5},
            {'size_bytes': '12345'},
            {'size_bytes': remote_db.MAX_CHANNEL_DB_BYTES + 1},
            None,
        ):
            with self.assertRaises(ValueError):
                remote_db.parse_size_bytes(bad)


class TestRemoteDbPushAndSshModes(unittest.TestCase):
    def setUp(self):
        remote_db.clear_ssh_cache()

    def test_local_mode_reads_local_file(self):
        with tempfile.NamedTemporaryFile(delete=False) as tf:
            tf.write(b'0' * 1_000_000)
            tf_path = tf.name
        try:
            ls = _FakeLocalSettings()
            settings_obj = SimpleNamespace(LND_DATABASE_PATH=tf_path)
            size_gb = remote_db.get_channeldb_file_size(ls, settings_obj)
            self.assertEqual(size_gb, 0.001)
            self.assertEqual(ls.store['RemoteFSEnabled'], '0')
        finally:
            os.unlink(tf_path)

    def test_push_mode_fresh_stale_and_unexpiring(self):
        ls = _FakeLocalSettings({
            'RemoteFSEnabled': '1',
            'RemoteFSMode': 'push',
            'RemoteFSMaxAge': '900',
        })
        settings_obj = SimpleNamespace(LND_DATABASE_PATH='/nonexistent/channel.db')

        # No pushed value yet -> 0
        self.assertEqual(remote_db.get_channeldb_file_size(ls, settings_obj, now_ts=2000), 0)

        # Record pushed size -> fresh
        res = remote_db.record_pushed_db_size(11270643712, ls, now_ts=2000)
        self.assertEqual(res['db_size_gb'], 11.271)
        self.assertEqual(remote_db.get_channeldb_file_size(ls, settings_obj, now_ts=2500), 11.271)

        # Stale past RemoteFSMaxAge (2000 + 901) -> 0
        self.assertEqual(remote_db.get_channeldb_file_size(ls, settings_obj, now_ts=2901), 0)

        # MaxAge 0 disables expiry
        ls.store['RemoteFSMaxAge'] = '0'
        self.assertEqual(remote_db.get_channeldb_file_size(ls, settings_obj, now_ts=999999), 11.271)

    def test_ssh_mode_closes_sockets_on_auth_error_and_caches_backoff(self):
        ls = _FakeLocalSettings({
            'RemoteFSEnabled': '1',
            'RemoteFSMode': 'ssh',
            'RemoteFSHost': '10.8.1.2',
            'RemoteFSUser': 'lndg-stat',
            'RemoteFSPort': '22',
            'RemoteFSPath': '/data/lnd/data/graph/mainnet/channel.db',
        })
        settings_obj = SimpleNamespace(LND_DATABASE_PATH='/nonexistent/channel.db')

        fake_ssh = MagicMock()
        fake_ssh.connect.side_effect = RuntimeError('Authentication failed.')
        fake_paramiko = SimpleNamespace(
            SSHClient=MagicMock(return_value=fake_ssh),
            RejectPolicy=MagicMock(return_value='reject'),
        )

        with patch.dict(sys.modules, {'paramiko': fake_paramiko}):
            # First call fails auth, MUST close ssh in finally, returns 0 (no local fallback crash)
            self.assertEqual(remote_db.get_channeldb_file_size(ls, settings_obj, now_mono=100.0), 0)
            fake_ssh.close.assert_called_once()
            _, kwargs = fake_ssh.connect.call_args
            self.assertEqual(kwargs['timeout'], remote_db.DEFAULT_SSH_TIMEOUT_SECONDS)
            self.assertEqual(kwargs['banner_timeout'], remote_db.DEFAULT_SSH_TIMEOUT_SECONDS)
            self.assertEqual(kwargs['auth_timeout'], remote_db.DEFAULT_SSH_TIMEOUT_SECONDS)

            # Second call within negative backoff TTL (15s) hits cache and does NOT reconnect
            self.assertEqual(remote_db.get_channeldb_file_size(ls, settings_obj, now_mono=105.0), 0)
            self.assertEqual(fake_ssh.connect.call_count, 1)

    def test_ssh_mode_explicit_key_and_positive_cache(self):
        ls = _FakeLocalSettings({
            'RemoteFSEnabled': '1',
            'RemoteFSMode': 'ssh',
            'RemoteFSHost': '10.8.1.2',
            'RemoteFSUser': 'lndg-stat',
            'RemoteFSPort': '22',
            'RemoteFSPath': '/data/lnd/data/graph/mainnet/channel.db',
        })
        settings_obj = SimpleNamespace(
            LND_DATABASE_PATH='/nonexistent/channel.db',
            REMOTE_FS_KEY_PATH='/etc/lndg/id_ed25519_stat',
        )

        fake_sftp = MagicMock()
        fake_sftp.stat.return_value = SimpleNamespace(st_size=5_500_000_000)
        fake_ssh = MagicMock()
        fake_ssh.open_sftp.return_value = fake_sftp
        fake_paramiko = SimpleNamespace(
            SSHClient=MagicMock(return_value=fake_ssh),
            RejectPolicy=MagicMock(return_value='reject'),
        )

        with patch.dict(sys.modules, {'paramiko': fake_paramiko}):
            self.assertEqual(remote_db.get_channeldb_file_size(ls, settings_obj, now_mono=200.0), 5.5)
            fake_sftp.close.assert_called_once()
            fake_ssh.close.assert_called_once()
            _, kwargs = fake_ssh.connect.call_args
            self.assertEqual(kwargs['key_filename'], '/etc/lndg/id_ed25519_stat')
            self.assertFalse(kwargs['look_for_keys'])
            self.assertFalse(kwargs['allow_agent'])

            # Within 60s TTL: returns cached value without a second SSH call
            self.assertEqual(remote_db.get_channeldb_file_size(ls, settings_obj, now_mono=230.0), 5.5)
            self.assertEqual(fake_ssh.connect.call_count, 1)


if __name__ == '__main__':
    unittest.main()
