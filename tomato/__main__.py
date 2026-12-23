import argparse
import os

import uvicorn
from dotenv import load_dotenv

PORTS = {"web": 8000, "agent": 8001, "worker": 8002}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("service", choices=PORTS)
    service = parser.parse_args().service
    load_dotenv()
    port = int(os.getenv("PORT", PORTS[service]))
    uvicorn.run(f"tomato.{service}:app", host="0.0.0.0", port=port, access_log=False)


if __name__ == "__main__":
    main()
