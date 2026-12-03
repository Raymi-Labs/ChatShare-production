"""Read-only identity proof for the E2E runner; no credentials in output."""
import json
import os

from .config import settings

if __name__ == "__main__":
    print(json.dumps({"environment_id": os.environ.get("CARPOOL_ENVIRONMENT_ID", ""),
                      "base": settings.public_origin, "chat": settings.mirror_origin,
                      "db_path": str(settings.db_path)}))
