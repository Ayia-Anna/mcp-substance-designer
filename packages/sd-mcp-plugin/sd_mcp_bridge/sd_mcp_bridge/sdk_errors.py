"""Designer 15.1 APIException bypasses except Exception, including in Qt slots."""

try:
    from sd.api.apiexception import APIException
except ImportError:  # Offline tests without Designer.

    class APIException(BaseException):
        pass


SDK_ERRORS = (Exception, APIException)
