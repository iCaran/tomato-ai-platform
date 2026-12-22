import argparse
import asyncio
import os

import uvicorn
from dotenv import load_dotenv

from . import worker


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("service", choices=["web", "worker", "agent"])
    service = parser.parse_args().service
    load_dotenv()
    if service == "worker":
        asyncio.run(worker.run())
        return
    port = int(os.getenv("PORT", "8000" if service == "web" else "8001"))
    uvicorn.run(f"tomato.{service}:app", host="0.0.0.0", port=port)


if __name__ == "__main__":
    main()
