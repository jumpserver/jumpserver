from django_redis.pool import ConnectionFactory, SentinelConnectionFactory


# django-redis keys pools by URL. Subscriptions use the same DB as the cache
# but need their own sockets and timeouts.
class PubSubConnectionFactory(ConnectionFactory):
    _pools = {}


class PubSubSentinelConnectionFactory(SentinelConnectionFactory):
    _pools = {}
