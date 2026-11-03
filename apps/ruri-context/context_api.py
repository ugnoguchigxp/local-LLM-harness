"""Private inference HTTP service; credentials and routing are supplied by LARM."""
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from contract import ApiError, unique_object
from engine import Engine


@asynccontextmanager
async def lifespan(app):
    app.state.engine = Engine(os.environ['RURI_CONTEXT_MODEL_ROOT'], Path(__file__).with_name('network.json'))
    yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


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
                raise ApiError('context_input_limit', 413)
        def non_finite(_):
            raise ValueError('non-finite JSON')
        body = json.loads(data, object_pairs_hook=unique_object, parse_constant=non_finite)
        return await run_in_threadpool(request.app.state.engine.predict, body)
    except ApiError as error:
        return JSONResponse(status_code=error.status, content={'error': {'code': error.code, 'message': error.code}})
    except (ValueError, UnicodeError):
        return JSONResponse(status_code=400, content={'error': {'code': 'invalid_context_request', 'message': 'invalid_context_request'}})
    except Exception:
        return JSONResponse(status_code=502, content={'error': {'code': 'context_inference_failed', 'message': 'context_inference_failed'}})
