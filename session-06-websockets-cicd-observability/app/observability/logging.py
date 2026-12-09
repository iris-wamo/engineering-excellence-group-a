import logging
import re

_TOKEN_QUERY_PATTERN = re.compile(r"([?&]token=)[^&\s\"']*", re.IGNORECASE)


class UvicornTokenRedactionFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        redacted_message = _TOKEN_QUERY_PATTERN.sub(r"\1[REDACTED]", message)
        if redacted_message != message:
            record.msg = redacted_message
            record.args = ()
        return True
