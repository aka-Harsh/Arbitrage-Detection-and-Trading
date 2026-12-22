"""Exception hierarchy."""

from __future__ import annotations


class ArbiterError(Exception):
    """Base class for all platform errors."""


class ConfigError(ArbiterError):
    """Configuration is missing or invalid."""


class VenueError(ArbiterError):
    """A venue returned an error or unusable data."""

    def __init__(self, venue: str, message: str) -> None:
        super().__init__(f"[{venue}] {message}")
        self.venue = venue


class RateLimitedError(VenueError):
    """The venue rejected a request because of rate limits."""

    def __init__(self, venue: str, retry_after_s: float | None, message: str = "rate limited") -> None:
        super().__init__(venue, message)
        self.retry_after_s = retry_after_s


class BookIntegrityError(VenueError):
    """A local order book no longer matches the venue: sequence gap, bad checksum or crossed book."""


class CredentialsMissingError(VenueError):
    """The venue needs API credentials that are not configured."""
