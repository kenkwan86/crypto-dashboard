"""In-memory source results; failures carry no response body or credentials."""

import hashlib
from dataclasses import dataclass, field


@dataclass
class Result:
    tables: dict = field(default_factory=dict)
    errors: dict = field(default_factory=dict)

    def add(self, table, rows):
        self.tables.setdefault(table, []).extend(rows)

    @property
    def degraded(self):
        return any(event.get('severity', 'error') != 'warning' for event in self.errors.values())

    def fail(self, source, error, *, severity='error'):
        response = getattr(error, 'response', None)
        body = response.content if response is not None else None
        self.errors[source] = dict(
            severity=severity,
            message=f'Source failed ({type(error).__name__})',
            response_bytes=len(body) if body is not None else getattr(error, 'response_bytes', None),
            response_sha256=hashlib.sha256(body).hexdigest() if body is not None
            else getattr(error, 'response_sha256', None),
        )

    def attempt(self, source, function):
        try:
            return function()
        except Exception as error:
            self.fail(source, error)
            return None
