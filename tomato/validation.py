from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse


async def invalid_request(request, exc):
    # Extra fields and nested dictionary keys can themselves contain secrets.
    fields = set()
    for error in exc.errors():
        source, *path = error["loc"]
        if path and isinstance(path[0], str) and error["type"] != "extra_forbidden":
            fields.add(path[0])
        else:
            fields.add(source)
    return JSONResponse({"detail": "Invalid request", "fields": sorted(fields)}, status_code=422)


handlers = {RequestValidationError: invalid_request}
