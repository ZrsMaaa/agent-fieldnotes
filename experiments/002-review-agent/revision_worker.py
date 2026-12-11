"""Run a single revision with a renewable claim and a bounded request budget."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from functools import partial
import time


# A model using asyncio.to_thread can occupy every default executor worker.
# Keep short claim transactions schedulable while those network calls are pending.
_store_threads = ThreadPoolExecutor(max_workers=4, thread_name_prefix="revision-store")
_finishing_calls = set()


def _store_call(method, *args, **kwargs):
    return asyncio.get_running_loop().run_in_executor(_store_threads, partial(method, *args, **kwargs))


def _finished_after_cancel(call):
    _finishing_calls.discard(call)
    if not call.cancelled():
        error = call.exception()
        if error is not None:
            call.get_loop().call_exception_handler({
                "message": "Revision generation failed after the worker stopped waiting",
                "exception": error,
                "task": call,
            })


async def run_revision(store, task_id, expected_revision, generate, *, ttl_seconds=120, timeout_seconds=300):
    """Return a ticket on submit, or None if acquisition or renewal fails to secure the claim.

    The budget covers acquiring the claim, waiting for generation and submitting.
    If the lease expires while the final submit waits for a write lock, the
    store raises ValueError. A caller can rediscover the current revision.
    Cancellation stops scheduling renewals. An external request may finish anyway;
    its late result cannot initiate a write. A submit already dispatched to SQLite
    may have committed and can be replayed using the same candidate.
    """
    claim = partial(store.claim_revision, task_id, expected_revision)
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
    lease = {"ttl_seconds": ttl_seconds, "not_after_ns": not_after_ns}
    async with asyncio.timeout_at(deadline):
        job = await _store_call(claim, **lease)
        if loop.time() >= deadline or time.time_ns() >= not_after_ns:
            raise TimeoutError("Revision claim exceeded its time budget")
        if job is None:
            return None

        task_id, expected_revision = job["ticket"]["task_id"], job["ticket"]["revision"]
        token = job["token"]
        call = asyncio.create_task(generate(job))
        try:
            while not call.done():
                done, _ = await asyncio.wait({call}, timeout=ttl_seconds / 3)
                if not done:
                    owned = await _store_call(store.renew_revision, task_id, expected_revision, token, **lease)
                    if not owned:
                        if call.done():
                            call.result()  # Preserve an error raised during renewal.
                        if time.time_ns() >= not_after_ns:
                            raise TimeoutError("Revision renewal exceeded its time budget")
                        return None

            candidate = call.result()
            if loop.time() >= deadline or time.time_ns() >= not_after_ns:
                raise TimeoutError("Revision generation exceeded its time budget")
            return await _store_call(store.submit, task_id, expected_revision, candidate, claim_token=token)
        finally:
            if not call.done():
                call.cancel()
                # A callback may suppress cancellation. Drain it without holding up takeover.
                _finishing_calls.add(call)
                call.add_done_callback(_finished_after_cancel)
            elif not call.cancelled():
                call.exception()
