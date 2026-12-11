"""Opções do pipeline, isoladas por subprocesso de uma conta."""

from contextlib import contextmanager

_config = {}


@contextmanager
def account_config(config):
    global _config
    previous = _config
    _config = config
    try:
        yield
    finally:
        _config = previous


def get_config():
    return _config


def output_formats():
    return get_config()["outputs"]


def option(name, default=None):
    return get_config().get("options", {}).get(name, default)


def env_bool(name, default=False):
    value = str(option(name, default)).strip().lower()
    if value not in ("true", "false", "1", "0"):
        raise ValueError(f"{name} deve ser true ou false.")
    return value in ("true", "1")
