from collections.abc import Mapping
import hmac
import logging
import os
import stat
import threading
import time

BYTES_TO_GB = 0.000000001
MIN_PUSH_TOKEN_LENGTH = 16
MAX_CHANNEL_DB_BYTES = 100 * 10**12  # 100 TB sanity bound
DEFAULT_PUSH_MAX_AGE_SECONDS = 900   # 15 minutes
DEFAULT_SSH_CACHE_TTL_SECONDS = 60
DEFAULT_SSH_ERROR_TTL_SECONDS = 15
DEFAULT_SSH_TIMEOUT_SECONDS = 5
DEFAULT_REMOTE_DB_PATH = '/home/admin/.lnd/data/graph/mainnet/channel.db'

_SSH_CACHE_LOCK = threading.Lock()
_SSH_CACHE = {}


def clear_ssh_cache():
    """Clear the in-memory SSH channel.db size cache (primarily for tests)."""
    with _SSH_CACHE_LOCK:
        _SSH_CACHE.clear()


def _get_or_create_setting(local_settings_model, key, default_value):
    setting, _ = local_settings_model.objects.get_or_create(
        key=key,
        defaults={'value': str(default_value)},
    )
    return setting.value


def _read_token_file(file_path, logger_obj=None):
    try:
        st = os.stat(file_path)
        if (st.st_mode & stat.S_IROTH) or (st.st_mode & stat.S_IWOTH):
            if logger_obj:
                logger_obj.warning(
                    f'Remote DB push token file {file_path} is world-accessible (recommend chmod 0600)'
                )
        with open(file_path, 'r', encoding='utf-8') as f:
            return f.read().strip()
    except OSError as exc:
        if logger_obj:
            logger_obj.error(f'Error reading remote DB push token file {file_path}: {exc}')
        return ''


def get_remote_db_push_token(settings_obj=None, logger_obj=None):
    """Load the scoped push bearer token from systemd credentials, file, or env.

    Deliberately never stored in LocalSettings so it cannot be read or modified
    through the /api/settings/ endpoint.
    """
    candidates = []

    cred_dir = os.environ.get('CREDENTIALS_DIRECTORY', '').strip()
    if cred_dir:
        cred_path = os.path.join(cred_dir, 'remote_db_push_token')
        if os.path.isfile(cred_path):
            candidates.append(('file', cred_path))

    token_file = (
        (getattr(settings_obj, 'REMOTE_DB_PUSH_TOKEN_FILE', None) if settings_obj else None)
        or os.environ.get('LNDG_REMOTE_DB_PUSH_TOKEN_FILE', '')
    )
    if isinstance(token_file, str) and token_file.strip():
        candidates.append(('file', os.path.expanduser(token_file.strip())))

    inline_token = (
        (getattr(settings_obj, 'REMOTE_DB_PUSH_TOKEN', None) if settings_obj else None)
        or os.environ.get('LNDG_REMOTE_DB_PUSH_TOKEN', '')
    )
    if isinstance(inline_token, str) and inline_token.strip():
        candidates.append(('inline', inline_token.strip()))

    for kind, value in candidates:
        token = _read_token_file(value, logger_obj) if kind == 'file' else value
        if token:
            if len(token) < MIN_PUSH_TOKEN_LENGTH:
                if logger_obj:
                    logger_obj.error(
                        f'Remote DB push token is shorter than {MIN_PUSH_TOKEN_LENGTH} characters; rejecting.'
                    )
                return None
            return token

    return None


def verify_push_token(auth_header, expected_token):
    """Verify an HTTP Authorization: Bearer <token> header in constant time."""
    if not expected_token or not isinstance(expected_token, str):
        return False
    if not auth_header or not isinstance(auth_header, str):
        return False
    parts = auth_header.strip().split()
    if len(parts) != 2 or parts[0].lower() != 'bearer':
        return False
    return hmac.compare_digest(parts[1], expected_token)


def parse_size_bytes(payload):
    """Validate and extract size_bytes from a push request payload."""
    if not isinstance(payload, Mapping) or 'size_bytes' not in payload:
        raise ValueError('Missing required integer field: size_bytes')
    val = payload['size_bytes']
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError('Field size_bytes must be an integer')
    if val < 0 or val > MAX_CHANNEL_DB_BYTES:
        raise ValueError(f'Field size_bytes must be between 0 and {MAX_CHANNEL_DB_BYTES}')
    return val


def record_pushed_db_size(size_bytes, local_settings_model, now_ts=None):
    """Persist pushed channel.db byte size and timestamp in LocalSettings."""
    ts = int(time.time() if now_ts is None else now_ts)
    local_settings_model.objects.update_or_create(
        key='RemoteFSCachedBytes',
        defaults={'value': str(size_bytes)},
    )
    local_settings_model.objects.update_or_create(
        key='RemoteFSCachedAt',
        defaults={'value': str(ts)},
    )
    return {
        'status': 'ok',
        'db_size_gb': round(size_bytes * BYTES_TO_GB, 3),
        'updated_at': ts,
    }


def _get_pushed_db_size(local_settings_model, logger_obj, now_ts=None):
    max_age_raw = _get_or_create_setting(
        local_settings_model, 'RemoteFSMaxAge', str(DEFAULT_PUSH_MAX_AGE_SECONDS)
    )
    try:
        max_age = int(max_age_raw)
    except (TypeError, ValueError):
        max_age = DEFAULT_PUSH_MAX_AGE_SECONDS

    bytes_setting = local_settings_model.objects.filter(key='RemoteFSCachedBytes').first()
    at_setting = local_settings_model.objects.filter(key='RemoteFSCachedAt').first()
    if not bytes_setting or not at_setting:
        return 0

    try:
        size_bytes = int(bytes_setting.value)
        cached_at = int(at_setting.value)
    except (TypeError, ValueError):
        return 0

    if size_bytes < 0 or size_bytes > MAX_CHANNEL_DB_BYTES:
        return 0

    now = int(time.time() if now_ts is None else now_ts)
    if max_age > 0 and (now - cached_at) > max_age:
        if logger_obj:
            logger_obj.warning(
                f'Pushed channel.db size is stale ({now - cached_at}s > RemoteFSMaxAge={max_age}s)'
            )
        return 0

    return round(size_bytes * BYTES_TO_GB, 3)


def _get_ssh_db_size(local_settings_model, settings_obj, logger_obj, now_mono=None):
    host_value = _get_or_create_setting(local_settings_model, 'RemoteFSHost', '').strip()
    user_value = _get_or_create_setting(local_settings_model, 'RemoteFSUser', '').strip()
    port_value = _get_or_create_setting(local_settings_model, 'RemoteFSPort', '22').strip()
    db_path_value = _get_or_create_setting(
        local_settings_model, 'RemoteFSPath', DEFAULT_REMOTE_DB_PATH
    ).strip()

    if not host_value or not user_value:
        if logger_obj:
            logger_obj.error('Remote file size SSH mode enabled, but RemoteFSHost or RemoteFSUser is not set')
        return 0

    port = int(port_value)
    channel_db_path = db_path_value or getattr(settings_obj, 'LND_DATABASE_PATH', DEFAULT_REMOTE_DB_PATH)
    key_path = (
        (getattr(settings_obj, 'REMOTE_FS_KEY_PATH', None) if settings_obj else None)
        or os.environ.get('LNDG_REMOTE_FS_KEY_PATH', '')
    )
    key_path = os.path.expanduser(key_path.strip()) if isinstance(key_path, str) and key_path.strip() else ''

    cache_key = (host_value, port, user_value, channel_db_path, key_path)
    monotonic_now = time.monotonic() if now_mono is None else now_mono
    with _SSH_CACHE_LOCK:
        cached = _SSH_CACHE.get(cache_key)
        if cached is not None and monotonic_now < cached[1]:
            return cached[0]

    import paramiko

    ssh = None
    sftp = None
    try:
        ssh = paramiko.SSHClient()
        ssh.load_system_host_keys()
        ssh.set_missing_host_key_policy(paramiko.RejectPolicy())

        connect_kwargs = {
            'hostname': host_value,
            'username': user_value,
            'port': port,
            'timeout': DEFAULT_SSH_TIMEOUT_SECONDS,
            'banner_timeout': DEFAULT_SSH_TIMEOUT_SECONDS,
            'auth_timeout': DEFAULT_SSH_TIMEOUT_SECONDS,
        }
        if key_path:
            connect_kwargs['key_filename'] = key_path
            connect_kwargs['look_for_keys'] = False
            connect_kwargs['allow_agent'] = False

        ssh.connect(**connect_kwargs)
        sftp = ssh.open_sftp()
        file_stat = sftp.stat(channel_db_path)
        size_gb = round(file_stat.st_size * BYTES_TO_GB, 3)

        with _SSH_CACHE_LOCK:
            _SSH_CACHE[cache_key] = (size_gb, monotonic_now + DEFAULT_SSH_CACHE_TTL_SECONDS)
        return size_gb
    except Exception as exc:
        if logger_obj:
            logger_obj.error(f'Error retrieving file size with paramiko: {exc}')
        with _SSH_CACHE_LOCK:
            _SSH_CACHE[cache_key] = (0, monotonic_now + DEFAULT_SSH_ERROR_TTL_SECONDS)
        return 0
    finally:
        if sftp is not None:
            try:
                sftp.close()
            except Exception:
                pass
        if ssh is not None:
            try:
                ssh.close()
            except Exception:
                pass


def get_channeldb_file_size(local_settings_model, settings_obj, logger_obj=None, now_ts=None, now_mono=None):
    """Retrieve channel.db size in GB via local filesystem, authenticated push cache, or hardened SSH."""
    log = logger_obj or logging.getLogger('django.lndg')
    try:
        enabled_raw = _get_or_create_setting(local_settings_model, 'RemoteFSEnabled', '0')
        enabled = str(enabled_raw).strip().lower() in ('1', 'true', 'yes')

        if not enabled:
            local_path = os.path.expanduser(getattr(settings_obj, 'LND_DATABASE_PATH', DEFAULT_REMOTE_DB_PATH))
            return round(os.path.getsize(local_path) * BYTES_TO_GB, 3)

        mode_raw = _get_or_create_setting(local_settings_model, 'RemoteFSMode', 'ssh')
        mode = str(mode_raw).strip().lower() or 'ssh'

        if mode == 'push':
            return _get_pushed_db_size(local_settings_model, log, now_ts=now_ts)
        if mode == 'ssh':
            return _get_ssh_db_size(local_settings_model, settings_obj, log, now_mono=now_mono)

        log.error(f'Unsupported RemoteFSMode: {mode!r} (expected "push" or "ssh")')
        return 0
    except Exception as exc:
        log.error(f'Error retrieving channel.db file size: {exc}')
        return 0
