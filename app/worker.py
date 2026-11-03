"""Legacy command and import compatibility for the Outbox worker."""

from app.workers.outbox import *  # noqa: F403


if __name__ == "__main__":
    main()
