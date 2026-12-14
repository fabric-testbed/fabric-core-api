"""Export the pilot's spec-from-code OpenAPI document.

Usage: PYTHONPATH=./server python -m fabric_api.openapi.export [out.json]

The pilot never touches swagger.yaml/auth_policy.yaml; its own contract is
generated from the FastAPI app (preserved operationIds). The committed-
artifact CI drift guard is deferred to post-gate Phase 9.
"""

import json
import sys

from fabric_api.main import create_app


def export(out_path: str = None) -> dict:
    spec = create_app().openapi()
    text = json.dumps(spec, indent=2, sort_keys=True) + "\n"
    if out_path:
        with open(out_path, "w") as fh:
            fh.write(text)
    else:
        sys.stdout.write(text)
    return spec


if __name__ == "__main__":
    export(sys.argv[1] if len(sys.argv) > 1 else None)
