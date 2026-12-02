"""ClickHouse's secondary backend endpoint, not a login protocol."""

CLICKHOUSE_HTTP_PROTOCOL = 'clickhouse_http'
CLICKHOUSE_HTTP_DEFAULT_PORT = 8123


def parse_clickhouse_http_port(value: object) -> int | None:
    text = str(value)
    if text.isascii() and text.isdecimal() and len(text) <= 5:
        port = int(text)
        if 1 <= port <= 65535:
            return port
    return None
