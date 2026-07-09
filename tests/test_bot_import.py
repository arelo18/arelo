import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class BotImportTests(unittest.TestCase):
    def test_feeds_lock_is_created_lazily(self) -> None:
        import bot

        self.assertIsNone(bot.feeds_lock)

        async def check() -> None:
            lock = await bot.get_feeds_lock()
            self.assertIs(lock, bot.feeds_lock)

        asyncio.run(check())


if __name__ == "__main__":
    unittest.main()
