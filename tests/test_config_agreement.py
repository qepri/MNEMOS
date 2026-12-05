"""Configuration has one source of truth for the embedding model (feature 011, US4, FR-010).

`.env` is the only place an operator sets EMBEDDING_MODEL / EMBEDDING_DIMENSION.
Every compose service that runs the backend image passes them through from it,
falling back to the settings defaults, so the app, the worker and the MCP server
cannot embed with different models. Nothing else (presets, override files,
.env.example) may name another model or dimension.
"""
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
BACKEND_SERVICES = ("app", "worker", "mcp")
KEYS = ("EMBEDDING_MODEL", "EMBEDDING_DIMENSION")


def _default(key):
    # Imported here, not at module scope: tests/conftest.py points the settings at
    # the test database before anything imports them.
    from config.settings import Settings
    return str(Settings.model_fields[key].default)


class _ComposeLoader(yaml.SafeLoader):
    """SafeLoader plus compose's own `!reset` / `!override` tags."""


def _construct_tagged(loader, node):
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    return loader.construct_scalar(node) or None


for _tag in ("!reset", "!override"):
    _ComposeLoader.add_constructor(_tag, _construct_tagged)


def _compose(name: str) -> dict:
    return yaml.load((ROOT / name).read_text(encoding="utf-8"), Loader=_ComposeLoader) or {}


def _environment(service: dict) -> dict:
    env = service.get("environment") or {}
    if isinstance(env, list):
        return dict(item.split("=", 1) if "=" in item else (item, None) for item in env)
    return {k: (None if v is None else str(v)) for k, v in env.items()}


def _env_file(path: Path) -> dict:
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    return values


def test_settings_defaults_match_the_stored_vector_column():
    # The column is vector(1024) from the migrations; the default model must fit it.
    assert _default("EMBEDDING_DIMENSION") == "1024"


@pytest.mark.parametrize("service", BACKEND_SERVICES)
def test_each_backend_service_passes_the_model_through_from_env(service):
    compose = _compose("docker-compose.yml")
    env = _environment(compose["services"][service])
    for key in KEYS:
        assert env.get(key) == f"${{{key}:-{_default(key)}}}", (service, key, env.get(key))
    assert env.get("EMBEDDING_PROVIDER") == f"${{EMBEDDING_PROVIDER:-{_default('EMBEDDING_PROVIDER')}}}"


@pytest.mark.parametrize("path", sorted(p.name for p in ROOT.glob("docker-compose*.yml") if p.name != "docker-compose.yml"))
def test_override_files_do_not_set_the_model(path):
    compose = _compose(path)
    for name, service in (compose.get("services") or {}).items():
        env = _environment(service or {})
        for key in KEYS:
            assert key not in env, f"{path}: service {name} sets {key}; set it in .env only"


def test_env_example_names_the_default_model():
    values = _env_file(ROOT / ".env.example")
    for key in KEYS:
        assert values.get(key) == _default(key), (key, values.get(key))


@pytest.mark.parametrize("path", sorted(p.name for p in (ROOT / "presets").glob("*.env")))
def test_presets_do_not_set_the_model(path):
    values = _env_file(ROOT / "presets" / path)
    for key in KEYS:
        assert key not in values, f"presets/{path} sets {key}: the column is fixed by the library"


def test_no_stale_model_names_remain_in_tracked_config():
    stale = re.compile(r"bge-base-en-v1\.5|all-MiniLM-L6-v2|bge-large-en-v1\.5")
    files = [ROOT / ".env.example", *ROOT.glob("docker-compose*.yml"), *(ROOT / "presets").glob("*.env")]
    offenders = [f.name for f in files if stale.search(f.read_text(encoding="utf-8"))]
    assert offenders == []


@pytest.mark.parametrize("service", BACKEND_SERVICES)
def test_torch_native_jit_is_disabled_in_backend_services(service):
    # torch 2.13 routes Qwen3's RoPE matmul to a Triton kernel on CUDA, which
    # needs a C compiler the image does not have: the first re-embed to
    # Qwen3-Embedding failed with "Failed to find C compiler" (T215). bge-m3
    # never hits that op. The switch falls back to the stock CUDA kernels.
    env = _environment(_compose("docker-compose.yml")["services"][service])
    assert env.get("TORCH_DISABLE_NATIVE_JIT") == "1", service
