class Rejected(Exception):
    def __init__(self, status, reason, **headers):
        self.status = status
        self.reason = reason
        self.headers = headers
        super().__init__(reason)
