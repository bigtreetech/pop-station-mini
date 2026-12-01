class SetupError(RuntimeError):
    def __init__(self, *args, details=None):
        super().__init__(*args)
        self.details = details


def error_message(exc):
    return exc.args[0] if isinstance(exc, SetupError) and exc.args else str(exc) or type(exc).__name__
