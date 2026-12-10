"""Public errors: stable reason code, safe diagnostic and CLI exit status."""


class RunnerError(Exception):
    def __init__(self, code: str, message: str, exit_code: int = 5, *, run_id=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code
        self.run_id = run_id
