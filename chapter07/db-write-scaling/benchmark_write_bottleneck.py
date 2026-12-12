import argparse
import concurrent.futures
import random
import threading
import time
import uuid
from collections import Counter
from io import BytesIO

import requests
from PIL import Image

WORDS = [
    "sunset",
    "mountain",
    "ocean",
    "travel",
    "street",
    "architecture",
    "portrait",
    "coffee",
    "forest",
    "skyline",
    "minimal",
    "summer",
    "night",
    "nature",
    "landscape",
    "golden",
    "shadow",
    "reflection",
    "bridge",
    "river",
]


def create_tiny_jpeg(size: int = 16) -> bytes:
    """Create a small valid RGB JPEG payload in memory."""
    img = Image.new("RGB", (size, size), color=(220, 90, 40))
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=70)
    return buf.getvalue()


def build_caption(rng: random.Random) -> str:
    """Build a unique multi-word hashtag caption without '@' mentions."""
    sample = rng.sample(WORDS, 8)
    tags = " ".join(f"#{word}" for word in sample[:4])
    return f"bench {uuid.uuid4().hex[:10]} {' '.join(sample)} {tags}"


def percentile(sorted_vals: list[float], pct: float) -> float:
    """Return the value at percentile pct (0.0 to 1.0) from a sorted list."""
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, int(len(sorted_vals) * pct))
    return sorted_vals[idx]


def setup_user_session(
    base_url: str, retries: int = 2
) -> tuple[requests.Session | None, str | None]:
    """Sign up a benchmark user via /users/signup/ and return an authenticated Session."""
    last_err = None
    for _ in range(retries + 1):
        session = requests.Session()
        signup_url = f"{base_url}/users/signup/"
        try:
            get_resp = session.get(signup_url, timeout=15)
            csrf_token = session.cookies.get("csrftoken")
            if get_resp.status_code != 200 or not csrf_token:
                last_err = f"signup GET status={get_resp.status_code} csrf={bool(csrf_token)}"
                continue

            username = f"bench_w_{uuid.uuid4().hex[:10]}"
            data = {
                "username_display": username,
                "first_name": "Write",
                "last_name": "Bench",
                "password": "password123",
                "password_confirm": "password123",
                "csrfmiddlewaretoken": csrf_token,
            }
            post_resp = session.post(
                signup_url,
                data=data,
                headers={"Referer": signup_url},
                allow_redirects=False,
                timeout=20,
            )
            if post_resp.status_code == 302:
                return session, None
            last_err = f"signup POST expected 302, got {post_resp.status_code}"
        except requests.exceptions.RequestException as exc:
            last_err = str(exc)
    return None, last_err


def upload_once(
    session: requests.Session,
    base_url: str,
    image_bytes: bytes,
    caption: str,
    timeout_s: float,
) -> tuple[float, str]:
    """Send one POST /photos/upload/ request and classify the response outcome."""
    upload_url = f"{base_url}/photos/upload/"
    csrf_token = session.cookies.get("csrftoken", "")
    start = time.monotonic()
    try:
        resp = session.post(
            upload_url,
            data={"caption": caption, "csrfmiddlewaretoken": csrf_token},
            files={"image": ("bench.jpg", image_bytes, "image/jpeg")},
            headers={"Referer": upload_url},
            allow_redirects=False,
            timeout=timeout_s,
        )
        elapsed = time.monotonic() - start
        location = resp.headers.get("Location", "")
        if resp.status_code == 302:
            if "/login/" in location:
                return elapsed, "auth_redirect"
            return elapsed, "ok"
        return elapsed, f"http_{resp.status_code}"
    except requests.exceptions.Timeout:
        return time.monotonic() - start, "timeout"
    except requests.exceptions.RequestException:
        return time.monotonic() - start, "conn_error"


def run_stage(
    sessions: list[requests.Session],
    concurrency: int,
    duration_s: float,
    base_url: str,
    image_bytes: bytes,
    timeout_s: float,
) -> dict:
    """Run sustained concurrent uploads for duration_s and aggregate metrics."""
    stop_event = threading.Event()
    lock = threading.Lock()
    latencies: list[float] = []
    counts: Counter[str] = Counter()

    def worker(worker_idx: int) -> None:
        session = sessions[worker_idx]
        rng = random.Random(worker_idx + int(time.time()))
        while not stop_event.is_set():
            elapsed, outcome = upload_once(
                session, base_url, image_bytes, build_caption(rng), timeout_s
            )
            with lock:
                latencies.append(elapsed)
                counts[outcome] += 1

    start = time.monotonic()
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as executor:
        futures = [executor.submit(worker, i) for i in range(concurrency)]
        time.sleep(duration_s)
        stop_event.set()
        concurrent.futures.wait(futures)

    wall = time.monotonic() - start
    latencies.sort()
    total = sum(counts.values())
    ok = counts.get("ok", 0)
    return {
        "concurrency": concurrency,
        "wall": wall,
        "total": total,
        "ok": ok,
        "errors": total - ok,
        "rps": ok / wall if wall > 0 else 0.0,
        "p50_ms": percentile(latencies, 0.50) * 1000,
        "p95_ms": percentile(latencies, 0.95) * 1000,
        "p99_ms": percentile(latencies, 0.99) * 1000,
        "counts": dict(counts),
    }


def run_self_test() -> None:
    """Verify payload generation, caption constraints, and percentile math offline."""
    jpeg = create_tiny_jpeg()
    assert jpeg[:2] == b"\xff\xd8" and len(jpeg) < 2048
    caption = build_caption(random.Random(1))
    assert "@" not in caption and "#" in caption
    assert percentile([1.0, 2.0, 3.0, 4.0], 0.50) == 3.0
    assert percentile([], 0.95) == 0.0
    print("Self-test passed.")


def main() -> None:
    parser = argparse.ArgumentParser(description="End-to-End PostgreSQL Write Bottleneck Test")
    parser.add_argument("--host", default="http://localhost", help="Base URL of Photoz app")
    parser.add_argument("--stages", default="25,75,150,300", help="Comma-separated concurrencies")
    parser.add_argument("--duration", type=float, default=20.0, help="Seconds per stage")
    parser.add_argument("--timeout", type=float, default=35.0, help="Per-request timeout seconds")
    parser.add_argument("--self-test", action="store_true", help="Run offline sanity checks")
    args = parser.parse_args()

    if args.self_test:
        run_self_test()
        return

    stages = [int(s.strip()) for s in args.stages.split(",") if s.strip()]
    max_users = max(stages)
    base_url = args.host.rstrip("/")
    image_bytes = create_tiny_jpeg()

    print(f"Preparing {max_users} authenticated sessions at {base_url}...")
    sessions: list[requests.Session] = []
    failures: list[str] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        futures = [executor.submit(setup_user_session, base_url) for _ in range(max_users)]
        for fut in concurrent.futures.as_completed(futures):
            sess, err = fut.result()
            if sess is not None:
                sessions.append(sess)
            elif err:
                failures.append(err)

    print(f"Ready: {len(sessions)}/{max_users} sessions.")
    if len(sessions) < max_users:
        print(f"Setup warning: {len(failures)} failed (sample: {failures[:3]})")
    if not sessions:
        return

    print("\nStage Results (POST /photos/upload/):")
    print(
        f"{'Conc':>5} {'Total':>7} {'OK':>7} {'Err':>6} {'OK/s':>8} "
        f"{'p50ms':>8} {'p95ms':>8} {'p99ms':>8}  Breakdown"
    )
    for conc in stages:
        active = min(conc, len(sessions))
        res = run_stage(sessions, active, args.duration, base_url, image_bytes, args.timeout)
        print(
            f"{res['concurrency']:>5} {res['total']:>7} {res['ok']:>7} {res['errors']:>6} "
            f"{res['rps']:>8.1f} {res['p50_ms']:>8.0f} {res['p95_ms']:>8.0f} "
            f"{res['p99_ms']:>8.0f}  {res['counts']}"
        )


if __name__ == "__main__":
    main()
