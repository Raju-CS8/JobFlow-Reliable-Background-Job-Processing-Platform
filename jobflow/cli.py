"""Command-line interface: ``jobflow api | worker | migrate``."""

import click

from jobflow.config import get_settings
from jobflow.logging_config import configure_logging


@click.group()
def cli() -> None:
    """JobFlow command-line tools."""


@cli.command()
@click.option("--worker-id", default=None, help="Unique id (default: host-pid-random).")
@click.option("--poll-interval", type=float, default=None, help="Idle poll seconds.")
def worker(worker_id: str | None, poll_interval: float | None) -> None:
    """Start a worker process (run several for parallelism)."""
    from dataclasses import replace

    from jobflow.worker.worker import Worker, WorkerConfig

    settings = get_settings()
    configure_logging(settings.log_level, settings.log_json)
    config = WorkerConfig.from_settings(settings)
    if poll_interval is not None:
        config = replace(config, poll_interval_seconds=poll_interval)
    Worker(config=config, worker_id=worker_id).run()


@cli.command()
@click.option("--host", default="127.0.0.1", show_default=True)
@click.option("--port", default=8000, show_default=True, type=int)
@click.option("--reload", is_flag=True, help="Auto-reload on code changes (development).")
def api(host: str, port: int, reload: bool) -> None:
    """Start the HTTP API."""
    import uvicorn

    uvicorn.run("jobflow.app:app", host=host, port=port, reload=reload)


@cli.command()
def migrate() -> None:
    """Apply database migrations (alembic upgrade head)."""
    from alembic.config import Config

    from alembic import command

    command.upgrade(Config("alembic.ini"), "head")
    click.echo("Database is up to date.")


if __name__ == "__main__":
    cli()
