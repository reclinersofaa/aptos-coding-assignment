import os


REPLICA_ID = os.getenv("REPLICA_ID", "local")
DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql://pos_user:pos_dev_password@localhost:5432/pos_ledger",
)
