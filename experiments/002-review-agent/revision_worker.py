"""Run a single revision with a renewable claim and a bounded request budget."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from functools import partial
import time


# A model using asyncio.to_thread can occupy every default executor worker.
# Keep short store transactions schedulable while those network calls are pending.
_store_threads = ThreadPoolExecutor(max_workers=4, thread_name_prefix="revision-store")
_finishing_calls = set()


def _store_call(method, *args, **kwargs):
    return asyncio.get_running_loop().run_in_executor(_store_threads, partial(method, *args, **kwargs))


async def finish_store_write(method, *args):
    """Keep a dispatched write queued even if its caller stops waiting."""
    write = _store_call(method, *args)
    try:
        return await asyncio.shield(write)
    except asyncio.CancelledError:
        write.add_done_callback(_finished_after_cancel)
        raise


def _finished_after_cancel(call):
    _finishing_calls.discard(call)
    if not call.cancelled():
        error = call.exception()
        if error is not None:
            call.get_loop().call_exception_handler({
                "message": "Revision operation failed after the worker stopped waiting",
                "exception": error,
                "task": call,
            })


async def run_revision(store, task_id, expected_revision, generate, *, ttl_seconds=120, timeout_seconds=300,
                       prepare=None):
    """Return a ticket on submit, or None if acquisition or renewal fails to secure the claim.

    The budget covers acquiring the claim, waiting for generation and submitting.
    If the lease expires while the final submit waits for a write lock, the
    store raises ValueError. A caller can rediscover the current revision.
    Cancellation stops scheduling renewals. An external request may finish anyway;
    its late result cannot initiate a write. A submit already dispatched to SQLite
    may have committed and can be replayed using the same candidate.
    """
    claim = partial(store.claim_revision, task_id, expected_revision)
    if prepare is not None:
        claim = partial(claim, prepare=prepare)
    return await _run_claim(store, claim, generate, ttl_seconds, timeout_seconds)


async def run_next_revision(store, generate, *, eligible_targets=None, ttl_seconds=120, timeout_seconds=300):
    """Run one available revision matching the store's optional complete-target filter."""
    claim = partial(store.claim_next_revision, eligible_targets=eligible_targets)
    return await _run_claim(store, claim, generate, ttl_seconds, timeout_seconds)


async def _run_claim(store, claim, generate, ttl_seconds, timeout_seconds):
    if type(timeout_seconds) not in (int, float) or not 0 < timeout_seconds <= 2**63 - 1:
        raise ValueError("timeout_seconds must be finite and positive")
    not_after_ns = time.time_ns() + int(timeout_seconds * 1_000_000_000)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    lease = {"ttl_seconds": ttl_seconds, "not_after_ns": not_after_ns, "include_expiry": True}

    def checked_now(operation):
        now = time.time_ns()
        if loop.time() >= deadline or now >= not_after_ns:
            raise TimeoutError(f"Revision {operation} exceeded its time budget")
        return now

    async with asyncio.timeout_at(deadline):
        job = await _store_call(claim, **lease)
        now = checked_now("claim")
        if job is None:
            return None

        task_id, expected_revision = job["ticket"]["task_id"], job["ticket"]["revision"]
        token = job["token"]
        expires_at_ns = job.pop("expires_at_ns")
        interval = ttl_seconds / 3
        renew_before_start = object()

        async def generate_if_current():
            # The task can sit in the event loop after it is scheduled.
            left_ns = expires_at_ns - checked_now("generation")
            if left_ns <= 0 or (expires_at_ns < not_after_ns and left_ns <= interval * 1_000_000_000):
                return renew_before_start
            return await generate(job)

        call = None
        try:
            while expires_at_ns and now < expires_at_ns:
                remaining = (expires_at_ns - now) / 1_000_000_000
                capped = expires_at_ns == not_after_ns
                if call is None:
                    call = asyncio.create_task(generate_if_current())
                wait = interval if capped else min(interval, remaining / 3)
                done, _ = await asyncio.wait({call}, timeout=wait)
                if done:
                    candidate = call.result()
                    if candidate is not renew_before_start:
                        checked_now("generation")
                        return await _store_call(store.submit, task_id, expected_revision, candidate, claim_token=token)
                    call = None
                now = checked_now("renewal")
                if now >= expires_at_ns:
                    return None
                if capped:
                    continue  # The request budget prevents any further extension.
                expires_at_ns = await _store_call(store.renew_revision, task_id, expected_revision, token, **lease)
                if call is not None and call.done():
                    call.result()  # Preserve a generation error raised during renewal.
                now = checked_now("renewal")
            return None
        finally:
            if call is not None:
                if not call.done():
                    call.cancel()
                    # A callback may suppress cancellation. Drain it without holding up takeover.
                    _finishing_calls.add(call)
                    call.add_done_callback(_finished_after_cancel)
                elif not call.cancelled():
                    call.exception()
