"""Janna Assistant's historical package and console entry point."""


def main() -> None:
    from .bot import main as run_bot

    run_bot()
