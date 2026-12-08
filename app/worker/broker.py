from taskiq_redis import ListQueueBroker

from app.config import get_settings

_settings = get_settings()

broker = ListQueueBroker(url=_settings.redis_url, queue_name=_settings.queue_name)
