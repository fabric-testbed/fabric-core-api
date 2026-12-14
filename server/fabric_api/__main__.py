"""Run the pilot locally: PYTHONPATH=./server python -m fabric_api

Binds 127.0.0.1:6001 (FASTAPI_PILOT_PORT to override). Local-only — there is
deliberately no compose service or deployment entrypoint for the pilot.
"""

import uvicorn

from fabric_api import config
from fabric_api.main import create_app

if __name__ == "__main__":
    uvicorn.run(create_app(), host="127.0.0.1", port=config.pilot_port())
