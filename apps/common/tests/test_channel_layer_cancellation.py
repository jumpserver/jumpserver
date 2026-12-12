import asyncio
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from common.cache import RedisChannelLayer


class RedisChannelLayerTests(IsolatedAsyncioTestCase):
    async def test_cancel_during_cleanup_does_not_start_another_blocking_read(self) -> None:
        layer = RedisChannelLayer()
        with patch.object(layer, 'connection') as connection:
            client = connection.return_value.__aenter__.return_value
            client.eval = AsyncMock(side_effect=asyncio.CancelledError)
            client.bzpopmin = AsyncMock(return_value=None)
            with self.assertRaises(asyncio.CancelledError):
                await layer._brpop_with_clean(0, 'test', 1)
            client.bzpopmin.assert_not_awaited()

    async def test_unsupported_eval_still_allows_receiving_messages(self) -> None:
        layer = RedisChannelLayer()
        with patch.object(layer, 'connection') as connection:
            client = connection.return_value.__aenter__.return_value
            client.eval = AsyncMock(side_effect=RuntimeError('EVAL disabled'))
            client.bzpopmin = AsyncMock(return_value=(b'test', b'message', 1.0))
            client.zadd = AsyncMock()
            self.assertEqual(await layer._brpop_with_clean(0, 'test', 1), b'message')
            client.zadd.assert_awaited_once_with(layer._backup_channel_name('test'), {b'message': 1.0})
