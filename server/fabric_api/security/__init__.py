"""Ported authentication primitives for the FastAPI stack (step 16a).

Auth logic is re-implemented here rather than imported from
swagger_server/response_code/*: the legacy modules are written against Flask
request/g and the sync Flask-SQLAlchemy session, and the import fence keeps
fabric_api clean of that chain. Behavioral parity with the legacy stack is
pinned at runtime by test_fastapi_auth_unit.py (constants, claim shapes,
lock keys) and test_fastapi_auth_live.py (A/B identity-tier matrix); the
pins retire with the Connexion stack at step 18.
"""
