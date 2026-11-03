class ServiceError(Exception):
    """Base exception for domain service failures."""


class ValidationError(ServiceError):
    """Raised when a service input violates a domain validation rule."""


class NotFoundError(ServiceError):
    """Raised when a requested domain resource does not exist."""


class ConflictError(ServiceError):
    """Raised when a uniqueness or optimistic revision constraint is violated."""


class ConstructionResultConflictError(ConflictError):
    """Raised when a build callback conflicts with the stored terminal state."""


class DeploymentResultConflictError(ConflictError):
    """Raised when a deployment callback conflicts with the stored terminal state."""


class DuplicateResourceError(ConflictError):
    """Raised when a resource conflicts with an existing unique value."""


class StaleRevisionError(ConflictError):
    """Raised when a mutation uses an outdated optimistic revision."""


class InvalidStateError(ConflictError):
    """Raised when an editorial state does not permit an operation."""


class ReferencedResourceError(ConflictError):
    """Raised when a resource cannot be removed while references exist."""


class PublicChangeNotAllowedError(ServiceError):
    """Raised when an operation would require public snapshots not enabled in 4.1."""


class EditorialDisabledError(ServiceError):
    """Raised when editorial operations are disabled for a site."""


class DeploymentInProgressError(ServiceError):
    """Raised when an active deployment blocks a public editorial change."""


class AuthenticationError(ServiceError):
    """Raised for generic invalid credentials or sessions."""


class ServiceCredentialError(ServiceError):
    """Raised when an internal service credential is missing or invalid."""


class CsrfError(ServiceError):
    """Raised when a CSRF token is absent or invalid."""


class OriginError(ServiceError):
    """Raised when a request origin is absent or not permitted."""


class RateLimitError(ServiceError):
    """Raised when login attempts exceed the local rate limit."""
