import redis
from redis.backoff import NoBackoff
from redis.retry import Retry
from redis.asyncio import Redis as AsyncRedis

from bot.config import REDIS_DB, REDIS_HOST, REDIS_PASSWORD, REDIS_PORT

# redis-py 8.x defaults socket_timeout to 5s, which breaks long-blocking
# commands. The longest blocking read is 30 seconds. Allow 5s for transport.
_options = dict(
    host=REDIS_HOST,
    port=REDIS_PORT,
    db=REDIS_DB,
    password=REDIS_PASSWORD,
    decode_responses=True,
    socket_connect_timeout=2,
)

redis_client = redis.Redis(**_options, socket_timeout=2, retry=Retry(NoBackoff(), 0))
blocking_redis_client = redis.Redis(**_options, socket_timeout=35, retry=Retry(NoBackoff(), 0))
# Voice consumers await BRPOP directly so cancellation can close the socket
# instead of leaving a blocked executor thread behind at shutdown.
async_redis_client = AsyncRedis(**_options, socket_timeout=35)
