from fastapi import FastAPI

from app.config import REPLICA_ID

app = FastAPI()


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "replica_id": REPLICA_ID}
