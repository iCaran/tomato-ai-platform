import asyncio


async def run():
    print("Worker ready (stub, no jobs consumed)", flush=True)
    await asyncio.Event().wait()
