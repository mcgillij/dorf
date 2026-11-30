import redis
from redis.asyncio import Redis as AsyncRedis

from bot.config import REDIS_DB, REDIS_HOST, REDIS_PASSWORD, REDIS_PORT

# redis-py 8.x defaults socket_timeout to 5s, which breaks long-blocking
# commands (BLPOP/BRPOP in workers). None restores the pre-8.x behavior.
_options = dict(
    host=REDIS_HOST,
    port=REDIS_PORT,
    db=REDIS_DB,
    password=REDIS_PASSWORD,
    decode_responses=True,
    socket_timeout=None,
)

redis_client = redis.Redis(**_options)
# Voice consumers await BRPOP directly so cancellation can close the socket
# instead of leaving a blocked executor thread behind at shutdown.
async_redis_client = AsyncRedis(**_options)
