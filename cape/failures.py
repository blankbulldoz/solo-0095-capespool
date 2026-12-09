class Rejected(Exception):
    def __init__(self, status, reason, headers=None, details=None, **extra_headers):
        self.status = status
        self.reason = reason
        self.headers = {**(headers or {}), **extra_headers}
        self.details = details or {}
        super().__init__(reason)
