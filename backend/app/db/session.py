from functools import cache
from sqlalchemy import Engine, create_engine
from app.config import Settings

@cache
def get_engine() -> Engine:
    return create_engine(
        Settings().database_url.get_secret_value(),
        pool_pre_ping=True,
        connect_args={"connect_timeout": 5},
    )
