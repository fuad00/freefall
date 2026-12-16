"""Ordered incremental decoding while a producer continues receiving audio."""

import asyncio


_END = object()


class Recording:
    """Own one backend stream and feed it bounded, ordered PCM chunks.

    The worker is never cancelled while backend code is running. Cancellation
    of a caller only stops that caller from waiting; ``close`` still joins the
    worker and lets the backend release its resources.
    """

    def __init__(self, stt, rate, *, max_bytes=24000 * 2 * 120):
        if type(max_bytes) is not int or max_bytes < 2 or max_bytes % 2:
            raise ValueError("audio limit must be a positive even byte count")
        self.stream = stt.create_stream(rate)
        self.text = ""
        # Two extra slots cover the final sentinel and one ordered snapshot
        # barrier without weakening the byte-derived audio-item bound.
        self._queue = asyncio.Queue(maxsize=max_bytes // 2 + 2)
        self._max_bytes = max_bytes
        self._accepted_bytes = 0
        self._ended = False
        self._finished = False
        self._result = None
        self._worker = asyncio.create_task(self._run())
        self._worker.add_done_callback(self._observe)

    @staticmethod
    def _observe(task):
        # A decoder can fail before its producer reaches finish/close. Retrieve
        # the exception now; awaiting the task still propagates it to callers.
        if not task.cancelled():
            task.exception()

    def push(self, pcm):
        if self._ended:
            raise RuntimeError("recording is finished")
        if not isinstance(pcm, bytes):
            raise TypeError("PCM chunk must be bytes")
        if len(pcm) % 2:
            raise ValueError("PCM16 chunk must have an even byte count")
        if self._accepted_bytes + len(pcm) > self._max_bytes:
            raise ValueError("recording exceeds audio limit")
        self._accepted_bytes += len(pcm)
        if pcm:
            self._queue.put_nowait(pcm)

    async def _run(self):
        error = None
        try:
            while True:
                pcm = await self._queue.get()
                if pcm is _END:
                    if self._finished:
                        self.text = await self.stream.feed(b"", final=True)
                        self._result = self.text
                    return self._result
                if isinstance(pcm, asyncio.Future):
                    pcm.set_result(self.text)
                    continue
                self.text = await self.stream.feed(pcm)
        except BaseException as exc:
            error = exc
            raise
        finally:
            try:
                await self.stream.close()
            except BaseException as exc:
                if error is None:
                    error = exc
                raise
            finally:
                while not self._queue.empty():
                    queued = self._queue.get_nowait()
                    if isinstance(queued, asyncio.Future) and not queued.done():
                        if error is None:
                            queued.set_result(self.text)
                        else:
                            queued.set_exception(error)

    def _abort(self):
        self._ended = True
        self._finished = False
        while not self._queue.empty():
            queued = self._queue.get_nowait()
            if isinstance(queued, asyncio.Future) and not queued.done():
                queued.cancel()
        if not self._worker.done():
            self._queue.put_nowait(_END)

    async def snapshot(self):
        """Return text after all chunks pushed before this call are decoded."""
        if self._ended:
            return self.text
        if self._worker.done():
            return self._worker.result()
        barrier = asyncio.get_running_loop().create_future()
        self._queue.put_nowait(barrier)
        return await asyncio.shield(barrier)

    async def _join(self):
        """Join the worker without propagating cancellation into backend code."""
        try:
            return await asyncio.shield(self._worker)
        except asyncio.CancelledError:
            # A caller cancellation must not strand a native/worker-thread
            # backend. Finish cleanup before allowing cancellation upstream.
            self._abort()
            while not self._worker.done():
                try:
                    await asyncio.shield(self._worker)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            raise

    async def finish(self):
        if not self._ended:
            self._ended = True
            self._finished = True
            self._queue.put_nowait(_END)
        return await self._join()

    async def close(self):
        """Abort queued audio and close the backend without a final decode."""
        self._abort()
        await self._join()
