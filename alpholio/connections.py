"""Saved provider credentials on the data volume. Never log secret values."""

import json
import os
import tempfile
from pathlib import Path

from pydantic import SecretStr

from alpholio.config import ACCOUNTS

PROVIDERS = ACCOUNTS
SECRET_FIELDS = {
    "isa": ("trading212_isa_api_key", "trading212_isa_secret_key"),
    "invest": ("trading212_invest_api_key", "trading212_invest_secret_key"),
    "ibkr": ("ibkr_flex_token",),
    "monzo": ("monzo_client_secret",),
}
PLAIN_FIELDS = {
    "isa": (),
    "invest": (),
    "ibkr": ("ibkr_flex_query_id", "ibkr_account_id"),
    "monzo": ("monzo_client_id", "monzo_account_id"),
}
SAVE_KEYS = {
    "isa": {"api_key": "trading212_isa_api_key", "secret_key": "trading212_isa_secret_key"},
    "invest": {"api_key": "trading212_invest_api_key", "secret_key": "trading212_invest_secret_key"},
    "ibkr": {"flex_token": "ibkr_flex_token", "flex_query_id": "ibkr_flex_query_id",
             "account_id": "ibkr_account_id"},
    "monzo": {"client_id": "monzo_client_id", "client_secret": "monzo_client_secret",
              "account_id": "monzo_account_id"},
}
REQUIRED = {
    "isa": ("trading212_isa_api_key", "trading212_isa_secret_key"),
    "invest": ("trading212_invest_api_key", "trading212_invest_secret_key"),
    "ibkr": ("ibkr_flex_token", "ibkr_flex_query_id"),
    "monzo": ("monzo_client_id", "monzo_client_secret"),
}


class ConnectionError(ValueError):
    pass


def connections_path(settings):
    override = getattr(settings, "connections_file", None)
    if override:
        return Path(override).expanduser()
    return Path(settings.db).expanduser().parent / "connections.json"


def _empty():
    return {name: {} for name in PROVIDERS}


def _chmod_private(path):
    os.chmod(path, 0o600)


def _ensure_private(path):
    """Tighten group/other bits after a Kubernetes fsGroup remount when we own the file."""
    info = path.stat()
    if info.st_uid != os.getuid():
        raise ConnectionError("Connections file permissions are too broad")
    if info.st_mode & 0o077:
        try:
            os.chmod(path, 0o600)
        except OSError:
            raise ConnectionError("Connections file permissions are too broad") from None
        info = path.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ConnectionError("Connections file permissions are too broad")
    return info


def load_saved(settings):
    path = connections_path(settings)
    if not path.is_file():
        return _empty()
    _ensure_private(path)
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        raise ConnectionError("Connections file is unreadable") from None
    saved = _empty()
    if not isinstance(data, dict):
        raise ConnectionError("Connections file is invalid")
    for name in PROVIDERS:
        item = data.get(name) or {}
        if not isinstance(item, dict):
            raise ConnectionError("Connections file is invalid")
        saved[name] = {key: value for key, value in item.items()
                       if isinstance(key, str) and isinstance(value, str) and value}
    return saved


def write_saved(settings, saved):
    path = connections_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {name: dict(saved.get(name) or {}) for name in PROVIDERS}
    fd, tmp = tempfile.mkstemp(prefix=".connections.", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(payload, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        _chmod_private(path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def _plain(value):
    if value is None:
        return None
    if isinstance(value, SecretStr):
        text = value.get_secret_value()
    else:
        text = str(value)
    text = text.strip()
    return text or None


def env_value(settings, field):
    return _plain(getattr(settings, field, None))


def saved_value(saved, provider, field):
    return _plain((saved.get(provider) or {}).get(field))


def resolved_value(settings, saved, provider, field):
    env = env_value(settings, field)
    if env:
        return env, "env"
    stored = saved_value(saved, provider, field)
    if stored:
        return stored, "saved"
    return None, None


def with_saved_credentials(settings):
    saved = load_saved(settings)
    updates = {}
    for provider in PROVIDERS:
        for field in SECRET_FIELDS[provider] + PLAIN_FIELDS[provider]:
            if env_value(settings, field):
                continue
            stored = saved_value(saved, provider, field)
            if not stored:
                continue
            updates[field] = SecretStr(stored) if field in SECRET_FIELDS[provider] else stored
    if not updates:
        return settings
    return settings.model_copy(update=updates)


def credentials_ready(settings, provider):
    return all(env_value(settings, field) for field in REQUIRED[provider])


def configured_accounts(settings):
    names = list(settings.accounts())
    effective = with_saved_credentials(settings)
    for name in PROVIDERS:
        if name not in names and credentials_ready(effective, name):
            names.append(name)
    return tuple(names)


def loop_accounts(settings):
    named = settings.accounts()
    if named:
        return named
    return configured_accounts(settings)


def mask_hint(value):
    text = _plain(value)
    if not text:
        return None
    if len(text) <= 4:
        return "••••"
    return text[-4:]


def provider_source(settings, saved, provider):
    sources = {resolved_value(settings, saved, provider, field)[1]
               for field in REQUIRED[provider]}
    sources.discard(None)
    if sources == {"env"}:
        return "env"
    if sources == {"saved"}:
        return "saved"
    if sources:
        return "mixed"
    return None


def save_provider(settings, provider, payload):
    if provider not in PROVIDERS:
        raise ConnectionError("Unknown provider")
    if not isinstance(payload, dict):
        raise ConnectionError("Expected a JSON object")
    saved = load_saved(settings)
    current = dict(saved.get(provider) or {})
    mapping = SAVE_KEYS[provider]
    changed = False
    for key, field in mapping.items():
        if key not in payload:
            continue
        value = payload[key]
        if value is None:
            current.pop(field, None)
            changed = True
            continue
        if not isinstance(value, str):
            raise ConnectionError("Credential fields must be text")
        text = value.strip()
        if not text:
            continue
        if field == "ibkr_flex_query_id" and not text.isdigit():
            raise ConnectionError("IBKR Flex Query ID must be numeric digits only")
        current[field] = text
        changed = True
    if not changed and not current:
        raise ConnectionError("No credentials supplied")
    saved[provider] = current
    write_saved(settings, saved)
    return saved


def clear_provider(settings, provider):
    if provider not in PROVIDERS:
        raise ConnectionError("Unknown provider")
    saved = load_saved(settings)
    saved[provider] = {}
    write_saved(settings, saved)
    if provider == "monzo":
        token = Path(settings.monzo_token_file).expanduser()
        for path in (token, token.with_name(token.name + ".lock")):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
        auth = connections_path(settings).with_name("monzo_oauth.json")
        try:
            auth.unlink()
        except FileNotFoundError:
            pass
    return saved


def monzo_authorized(settings):
    path = Path(settings.monzo_token_file).expanduser()
    return path.is_file() and not (path.stat().st_mode & 0o077)


def oauth_meta_path(settings):
    return connections_path(settings).with_name("monzo_oauth.json")


def save_oauth_meta(settings, data):
    path = oauth_meta_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".monzo-oauth.", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(data, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        _chmod_private(path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_oauth_meta(settings):
    path = oauth_meta_path(settings)
    if not path.is_file() or path.stat().st_mode & 0o077:
        return {}
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}
