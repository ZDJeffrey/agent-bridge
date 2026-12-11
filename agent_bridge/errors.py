from __future__ import annotations


class BridgeError(Exception):
    """Raised when a bridge validation, safety fuse, or adapter execution fails."""

    def __init__(self, message: str, exit_code: int = 2) -> None:
        super().__init__(message)
        self.exit_code = exit_code
