"""Low-cardinality WebSocket metrics shared with the metrics endpoint."""

from prometheus_client import Counter, Gauge

WS_CONNECTIONS = Gauge(
    "ws_connections",
    "Number of connected WebSocket clients in this API process",
)
WS_MESSAGES_SENT = Counter(
    "ws_messages_sent",
    "Number of WebSocket messages sent successfully",
)
WS_MESSAGES_DROPPED = Counter(
    "ws_messages_dropped",
    "Number of WebSocket messages dropped due to slow or disconnected clients",
)
