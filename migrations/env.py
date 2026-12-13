from os import environ

from alembic import context
from sqlalchemy import create_engine


engine = create_engine(environ["PODCAST_FLOW_DATABASE_URL"], hide_parameters=True)
with engine.connect() as connection:
    context.configure(connection=connection)
    with context.begin_transaction():
        context.run_migrations()
engine.dispose()
