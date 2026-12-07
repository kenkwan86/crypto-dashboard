"""Opt-in request diagnostics; generation markers come from artifact contents."""


class TracedSnapshot:
    def __init__(self, snapshot):
        self.snapshot = snapshot
        self.reads = {}

    def __getattr__(self, name):
        return getattr(self.snapshot, name)

    def table(self, name):
        value = self.snapshot.table(name)
        ids = [] if value is None or 'generation_id' not in value else sorted(
            value.generation_id.dropna().astype(str).unique().tolist())
        self.reads.setdefault(name, []).append(ids)
        return value

    def json(self, name):
        value = self.snapshot.json(name)
        ids = [str(value['generation_id'])] if isinstance(value, dict) and 'generation_id' in value else []
        self.reads.setdefault(name, []).append(ids)
        return value

    def report(self):
        return {'generation_id': self.generation_id, 'artifacts': self.reads}
