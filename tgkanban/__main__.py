from __future__ import annotations

import asyncio
import sys

from .cli import main


def run_sync(coro) -> int:
    """Запуск async-слоя из обычного main."""
    try:
        return asyncio.run(coro)
    except (KeyboardInterrupt, SystemExit):
        return 0


bot_layer_run_sync = run_sync

if __name__ == "__main__":
    sys.exit(main())
