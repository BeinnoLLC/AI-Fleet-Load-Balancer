"""One in-flight diagnostic per physical host, across all callers."""
import asyncio

class HostScheduler:
    def __init__(self, concurrency=4):
        self.slots = asyncio.Semaphore(max(1, min(4, concurrency)))
        self.hosts = {}

    async def run(self, machine, execute):
        lock = self.hosts.setdefault(machine or 'unknown', asyncio.Lock())
        async with lock:
            async with self.slots:
                return await execute()
