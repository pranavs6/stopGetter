class StopGetterError(Exception):
    pass


class ConfigError(StopGetterError):
    pass


class InputDataError(StopGetterError):
    pass


class OsrmError(StopGetterError):
    pass


class OsrmUnavailable(OsrmError):
    pass


class OsrmNoResult(OsrmError):
    pass


class FetchError(StopGetterError):
    pass
