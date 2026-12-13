"""Standalone Router Provider. Never logs request bodies or exception details."""
from contextlib import asynccontextmanager
import json
import os
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from contract import RouterError
from engine import Engine


@asynccontextmanager
async def lifespan(app):
    app.state.engine = Engine(os.environ['ROUTER_MODEL_ROOT'], os.environ['ROUTER_MANIFEST'],
                              int(os.environ.get('ROUTER_THREADS', '4')))
    yield


app = FastAPI(lifespan=lifespan)


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise RouterError('invalid_system_one_request')
        result[key] = value
    return result


@app.get('/health')
def health(request: Request):
    return request.app.state.engine.health()


@app.post('/v1/systemone')
async def predict(request: Request):
    try:
        data = bytearray()
        async for chunk in request.stream():
            data.extend(chunk)
            if len(data) > 2 * 1024 * 1024:
                raise RouterError('router_input_limit')
        body = json.loads(data, object_pairs_hook=unique_object,
                          parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        # The event loop stays available for health checks and busy rejections.
        from starlette.concurrency import run_in_threadpool
        return await run_in_threadpool(request.app.state.engine.predict, body)
    except RouterError as error:
        return JSONResponse(status_code=error.status, content={'error': {'code': error.code, 'message': error.code}})
    except (ValueError, UnicodeError):
        return JSONResponse(status_code=400, content={'error': {'code': 'invalid_system_one_request'}})
    except Exception:
        return JSONResponse(status_code=503, content={'error': {'code': 'router_unavailable'}})
