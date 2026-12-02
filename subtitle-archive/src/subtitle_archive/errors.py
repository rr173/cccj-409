class ArchiveError(Exception):
    """Base class for expected archive/domain errors."""

    status_code = 400


class NotFoundError(ArchiveError):
    status_code = 404


class ConflictError(ArchiveError):
    status_code = 409


class ValidationError(ArchiveError):
    status_code = 422


class CitationExpiredError(ArchiveError):
    """Raised internally when a cited line occurrence is absent."""

    status_code = 410
