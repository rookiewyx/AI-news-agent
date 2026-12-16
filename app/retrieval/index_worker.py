"""Single background owner of the local vector cache, independent of feed scheduling."""
import asyncio
import logging
from threading import Event

from app.storage.store import Store


logger = logging.getLogger(__name__)


class IndexWorker:
    def __init__(self, store: Store):
        self.store = store
        self._wake = asyncio.Event()
        self._stop = Event()
        self._task: asyncio.Task | None = None
        self._state = "disabled" if store.read_only or store.vector_index is None else "queued"
        self._progress = {"indexed": 0, "total": 0}

    def status(self):
        return {"state": self._state, **self._progress}

    def start(self):
        if self._state == "queued" and self._task is None:
            self._task = asyncio.create_task(self._run(), name="radar-index")
            self.request()

    def request(self):
        """Coalesce refresh notifications, including those arriving during a build."""
        if self._task is not None and not self._stop.is_set():
            if self._state != "building":
                self._state = "queued"
            self._wake.set()

    async def close(self):
        if self._task is not None:
            self._stop.set()
            self._wake.set()
            await self._task  # Finish the current batch before closing the workspace.
            self._state = "stopped"

    async def _run(self):
        loop = asyncio.get_running_loop()

        def report(progress):
            loop.call_soon_threadsafe(self._progress.update, progress)

        while not self._stop.is_set():
            await self._wake.wait()
            self._wake.clear()
            if self._stop.is_set():
                break
            self._state = "building"
            try:
                await asyncio.to_thread(self.store.prepare_index, on_progress=report, stop=self._stop)
                self._state = "ready"
            except Exception as error:
                # A later refresh or restart retries any uncommitted batches.
                logger.warning("Vector indexing failed (%s). BM25 remains available.", type(error).__name__)
                self._state = "error"
