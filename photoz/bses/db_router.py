import concurrent.futures
import contextlib
import hashlib
import random
import secrets
import threading
import zlib
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator

from django.conf import settings
from django.db import connections

from bses.id_generator import extract_logical_shard, generate_id, is_legacy_id
from bses.ryw_middleware import (
    get_force_primary_until,
    is_primary_forced,
    set_force_primary_until,
)

LOGICAL_SHARD_COUNT = 1024

_shard_local = threading.local()


def get_configured_shard_aliases() -> list[str]:
    """Return sorted primary physical shard aliases configured in settings.DATABASES."""
    aliases = [
        alias
        for alias in settings.DATABASES
        if alias.startswith("shard_") and "_replica" not in alias
    ]
    return sorted(aliases, key=lambda name: int(name.split("_")[1]))


def has_shards_configured() -> bool:
    """Return True when at least one physical shard database is configured."""
    return len(get_configured_shard_aliases()) > 0


def build_logical_shard_map(
    physical_shard_count: int,
    node_names: list[str] | None = None,
) -> dict[int, int]:
    """Map all 1,024 logical buckets across physical shards via HRW hashing."""
    names = (
        list(node_names)
        if node_names is not None
        else [f"shard_{idx}" for idx in range(max(physical_shard_count, 0))]
    )
    if not names:
        return {}
    if len(names) == 1:
        return dict.fromkeys(range(LOGICAL_SHARD_COUNT), int(names[0].split("_")[1]))
    placement = plan_rebalance_rendezvous(names)
    return {bucket: int(node.split("_")[1]) for bucket, node in placement.items()}


def get_logical_shard_for_key(key: str | int) -> int:
    """Compute permanent logical bucket (0..1023) from a deterministic routing key."""
    return zlib.crc32(str(key).encode("utf-8")) % LOGICAL_SHARD_COUNT


def get_physical_shard(logical_shard: int, physical_shard_count: int) -> int:
    """Resolve physical shard index for a logical bucket."""
    shard_map = getattr(settings, "LOGICAL_SHARD_MAP", None)
    if shard_map and logical_shard in shard_map:
        return int(shard_map[logical_shard])
    configured = get_configured_shard_aliases()
    return build_logical_shard_map(physical_shard_count, node_names=configured or None)[
        logical_shard
    ]


def _pick_default_read_alias(for_write: bool) -> str:
    if for_write or is_primary_forced():
        return "default"
    replicas = [alias for alias in settings.DATABASES if alias.startswith("replica_")]
    if replicas:
        return random.choice(replicas)
    return "replica" if "replica" in settings.DATABASES else "default"


def get_default_db_alias(for_write: bool = False) -> str:
    """Return the default primary or replica DB alias respecting RYW."""
    return _pick_default_read_alias(for_write=for_write)


def pick_shard_read_alias(primary_alias: str) -> str:
    """Choose a replica alias for primary_alias (supports 1 or many replicas per shard)."""
    prefix = f"{primary_alias}_replica"
    replicas = [
        alias for alias in settings.DATABASES if alias == prefix or alias.startswith(f"{prefix}_")
    ]
    if replicas:
        return random.choice(replicas)
    return primary_alias


def get_active_shard_aliases(for_write: bool = False) -> list[str]:
    """Return configured physical shard primary (or replica) aliases respecting RYW."""
    if not has_shards_configured():
        return [_pick_default_read_alias(for_write=for_write)]
    aliases: list[str] = []
    for primary in get_configured_shard_aliases():
        if for_write or is_primary_forced():
            aliases.append(primary)
        else:
            aliases.append(pick_shard_read_alias(primary))
    return aliases


def get_shard_alias(logical_shard: int, for_write: bool = True) -> str:
    """Resolve the Django DATABASES alias for a logical bucket, respecting RYW and replicas."""
    shard_aliases = get_configured_shard_aliases()
    if not shard_aliases:
        return _pick_default_read_alias(for_write=for_write)

    phys = get_physical_shard(logical_shard, len(shard_aliases))
    primary_alias = f"shard_{phys}"
    if for_write or is_primary_forced():
        return primary_alias

    return pick_shard_read_alias(primary_alias)


def get_shard_alias_for_key(key: str | int, for_write: bool = True) -> str:
    """Resolve DB alias directly from a key (e.g., user_id, username_display)."""
    return get_shard_alias(get_logical_shard_for_key(key), for_write=for_write)


def get_shard_alias_for_entity(entity_id: int, for_write: bool = True) -> str:
    """Resolve DB alias from a Snowflake entity ID (or 'default' for legacy BIGSERIAL IDs)."""
    if is_legacy_id(entity_id):
        return _pick_default_read_alias(for_write=for_write)
    return get_shard_alias(extract_logical_shard(entity_id), for_write=for_write)


def generate_entity_id_for_key(key: str | int) -> int:
    """Generate a 64-bit Snowflake ID carrying the key's logical shard."""
    return generate_id(get_logical_shard_for_key(key))


def generate_random_entity_id() -> int:
    """Generate a Snowflake ID in a random logical bucket (0..1023) for key-less entities."""
    return generate_id(secrets.randbelow(LOGICAL_SHARD_COUNT))


def assign_snowflake_pk(
    instance,
    routing_key: str | int | None = None,
    force_insert: bool = False,
) -> bool:
    """Populate Snowflake PK on unsaved instances and avoid a wasted pre-insert UPDATE."""
    if instance.pk is None:
        instance.pk = (
            generate_entity_id_for_key(routing_key)
            if routing_key is not None
            else generate_random_entity_id()
        )
        if instance._state.adding:
            return True
    return force_insert


def group_keys_by_shard(
    keys: Iterable[str | int], for_write: bool = True
) -> dict[str, list[str | int]]:
    """Group routing keys (e.g., user_ids) by their target DB alias."""
    grouped: dict[str, list[str | int]] = defaultdict(list)
    for key in keys:
        grouped[get_shard_alias_for_key(key, for_write=for_write)].append(key)
    return dict(grouped)


def group_entity_ids_by_shard(
    entity_ids: Iterable[int], for_write: bool = True
) -> dict[str, list[int]]:
    """Group Snowflake (and legacy) entity IDs by their target DB alias."""
    grouped: dict[str, list[int]] = defaultdict(list)
    for eid in entity_ids:
        grouped[get_shard_alias_for_entity(eid, for_write=for_write)].append(eid)
    return dict(grouped)


def get_active_shard_alias() -> str | None:
    """Return the thread-local shard DB alias set by shard_context(), if any."""
    return getattr(_shard_local, "active_alias", None)


@contextlib.contextmanager
def shard_context(alias: str) -> Iterator[str]:
    """Bind a DB alias onto the current thread for explicit ORM operations."""
    prev = get_active_shard_alias()
    _shard_local.active_alias = alias
    try:
        yield alias
    finally:
        _shard_local.active_alias = prev


def plan_rebalance_rendezvous(node_names: list[str]) -> dict[int, str]:
    """Offline planner using Highest Random Weight (HRW) hashing to minimize bucket moves."""
    if not node_names:
        raise ValueError("node_names must be non-empty")
    return {
        bucket: max(
            node_names,
            key=lambda node, b=bucket: hashlib.sha256(f"{b}:{node}".encode()).hexdigest(),
        )
        for bucket in range(LOGICAL_SHARD_COUNT)
    }


def run_in_shard_threads[T](
    tasks: list[tuple[Callable[..., T], tuple, dict]],
    max_workers: int = 4,
) -> list[T]:
    """Run shard queries in parallel while propagating RYW deadlines and closing DB sockets."""
    if not tasks:
        return []

    parent_force_until = get_force_primary_until()

    def _run_one(fn: Callable[..., T], args: tuple, kwargs: dict) -> T:
        prev_force_until = get_force_primary_until()
        set_force_primary_until(parent_force_until)
        try:
            return fn(*args, **kwargs)
        finally:
            set_force_primary_until(prev_force_until)
            connections.close_all()

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=min(max_workers, len(tasks))
    ) as executor:
        futures = [executor.submit(_run_one, fn, args, kwargs) for fn, args, kwargs in tasks]
        return [fut.result() for fut in futures]
