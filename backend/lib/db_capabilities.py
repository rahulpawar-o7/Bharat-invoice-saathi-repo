"""
Is multi-document ACID transaction support available on this MongoDB deployment?

MongoDB transactions need a replica set (or a sharded cluster). A standalone mongod, which is how many small
deployments and local setups run, rejects them. Vyastha's stock verification is therefore designed to be safe
WITHOUT transactions (see purchase_inventory: single-document atomic updates, an applied-line record on the
product, an undo journal and deterministic crash recovery), and this probe only reports what the server could
additionally offer. It never changes behaviour; it is logged at start-up so operators know which situation applies.
"""

from __future__ import annotations

from typing import Any, Dict


async def detect_transaction_support(client: Any) -> Dict[str, Any]:
    try:
        info = await client.admin.command("hello")
    except Exception as exc:                          # permissions, network, very old server
        return {"supported": False, "topology": "unknown", "reason": f"could not query the server: {str(exc)[:120]}"}
    if info.get("setName"):
        return {"supported": True, "topology": "replica_set", "set_name": info["setName"]}
    if info.get("msg") == "isdbgrid":
        return {"supported": True, "topology": "sharded"}
    return {"supported": False, "topology": "standalone",
            "reason": "standalone MongoDB: multi-document transactions are unavailable; the compensating recovery path is used"}
