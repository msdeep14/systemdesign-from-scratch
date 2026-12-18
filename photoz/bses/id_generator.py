import hashlib
import os
import socket
import threading
import time

LOGICAL_SHARD_BITS = 10
WORKER_SLOT_BITS = 5
SEQUENCE_BITS = 7

SHARD_SHIFT = WORKER_SLOT_BITS + SEQUENCE_BITS  # 12 bits below shard slot
TIMESTAMP_SHIFT = LOGICAL_SHARD_BITS + SHARD_SHIFT  # 22 bits below ms timestamp

MAX_LOGICAL_SHARD = (1 << LOGICAL_SHARD_BITS) - 1
WORKER_SLOT_MASK = (1 << WORKER_SLOT_BITS) - 1
SEQUENCE_MASK = (1 << SEQUENCE_BITS) - 1

# 2024-01-01T00:00:00Z in milliseconds (gives 69+ years inside 41 timestamp bits).
CUSTOM_EPOCH_MS = 1_704_067_200_000

# Any Snowflake ID generated after epoch + ~16 min sits >= 2^42, separating it from BIGSERIAL IDs.
LEGACY_ID_CUTOFF = 1 << 42


def _compute_worker_slot() -> int:
    # shortcut: 5-bit process slot hashes host+pid+time to cut cross-worker collisions;
    # assign explicit per-worker IDs via env/Consul if scaling >32 concurrent processes per shard.
    raw = f"{socket.gethostname()}:{os.getpid()}:{time.time_ns()}".encode()
    return int.from_bytes(hashlib.sha256(raw).digest()[:2], "big") & WORKER_SLOT_MASK


_WORKER_SLOT = _compute_worker_slot()
_LOCK = threading.Lock()
_state = {"last_ms": -1, "sequence": 0}


def _now_ms() -> int:
    return (time.time_ns() // 1_000_000) - CUSTOM_EPOCH_MS


def generate_id(logical_shard: int) -> int:
    """Generate a signed 64-bit Snowflake ID with an embedded 10-bit logical_shard."""
    if not 0 <= logical_shard <= MAX_LOGICAL_SHARD:
        raise ValueError(f"logical_shard must be in [0, {MAX_LOGICAL_SHARD}], got {logical_shard}")

    with _LOCK:
        now_ms = max(_now_ms(), _state["last_ms"])

        if now_ms == _state["last_ms"]:
            seq = (_state["sequence"] + 1) & SEQUENCE_MASK
            if seq == 0:
                while now_ms <= _state["last_ms"]:
                    time.sleep(0.0005)
                    now_ms = _now_ms()
        else:
            seq = 0

        _state["last_ms"] = now_ms
        _state["sequence"] = seq

    return (
        (now_ms << TIMESTAMP_SHIFT)
        | (logical_shard << SHARD_SHIFT)
        | (_WORKER_SLOT << SEQUENCE_BITS)
        | seq
    )


def extract_logical_shard(entity_id: int) -> int:
    """Extract the 10-bit logical shard embedded inside a Snowflake entity ID."""
    if entity_id < LEGACY_ID_CUTOFF:
        raise ValueError(f"entity_id {entity_id} is below LEGACY_ID_CUTOFF ({LEGACY_ID_CUTOFF})")
    return (entity_id >> SHARD_SHIFT) & MAX_LOGICAL_SHARD


def is_legacy_id(entity_id: int) -> bool:
    """Return True if entity_id predates Snowflake ID encoding."""
    return entity_id < LEGACY_ID_CUTOFF
