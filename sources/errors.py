"""Problems that a source reports to a person."""


class SourceError(ValueError):
    """The source could not be read. The message says what to do or what failed."""


class Unreachable(SourceError):
    """Nothing else can be read now either, so the rest of this read is pointless."""


class NotAvailable(SourceError):
    """This address does not exist or is not allowed, so asking again will not help."""
