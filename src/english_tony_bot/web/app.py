"""Independent FastAPI Task Dashboard. No Telegram polling/AI/IMAP imports."""

import logging
import sqlite3
from importlib.resources import files
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Path, Query
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response

from ..services.task_dates import today_moscow
from ..storage.tasks import TaskConflict, TaskStore
from .auth import ForbiddenUser, InvalidInitData, validate_init_data
from .config import WebSettings
from .schemas import Dashboard, StatusChange, TaskFilter, TaskList, TaskView, TaskCreate, TaskEdit

logger = logging.getLogger(__name__)


def create_app(settings=None, store=None):
    settings = WebSettings.from_env() if settings is None else settings
    store = TaskStore(settings.data_dir / "tasks.db") if store is None else store
    api = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @api.middleware("http")
    async def security_headers(request, call_next):
        try:
            result = await call_next(request)
        except Exception as error:
            logger.warning("Task API failed (%s)", type(error).__name__)
            result = JSONResponse({"detail": "Сервис временно недоступен"}, status_code=500)
        result.headers["Cache-Control"] = "no-store"
        result.headers["X-Content-Type-Options"] = "nosniff"
        result.headers["Referrer-Policy"] = "no-referrer"
        result.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self' https://telegram.org; "
            "style-src 'self'; connect-src 'self'; img-src 'self' data:; "
            "base-uri 'none'; object-src 'none'; form-action 'none'"
        )
        return result

    @api.exception_handler(RequestValidationError)
    async def invalid_request(request, error):
        return JSONResponse({"detail": "Некорректный запрос"}, status_code=422)

    async def failure(request, error):
        logger.warning("Task API failed (%s)", type(error).__name__)
        return JSONResponse({"detail": "Сервис задач временно недоступен"}, status_code=503)

    @api.exception_handler(TaskConflict)
    async def conflict(request, error):
        return JSONResponse({"detail": "Задача уже была изменена. Обновите карточку и повторите."}, status_code=409)

    api.add_exception_handler(sqlite3.Error, failure)
    api.add_exception_handler(OSError, failure)

    def authenticate(authorization: Annotated[str | None, Header()] = None):
        if not authorization or not authorization.startswith("tma "):
            raise HTTPException(401, "Откройте панель из Telegram")
        if not settings.enabled or not settings.bot_token:
            raise HTTPException(503, "Панель пока не настроена")
        try:
            return validate_init_data(authorization[4:], settings.bot_token,
                                      settings.allowed_user_ids, settings.auth_max_age_seconds)
        except InvalidInitData:
            raise HTTPException(401, "Откройте панель из Telegram") from None
        except ForbiddenUser:
            raise HTTPException(403, "Доступ запрещён") from None

    @api.get("/health")
    def health():
        return {"status": "ok"}

    @api.get("/api/dashboard", response_model=Dashboard, dependencies=[Depends(authenticate)])
    def dashboard():
        return store.dashboard(today_moscow())

    @api.get("/api/tasks", response_model=TaskList, dependencies=[Depends(authenticate)])
    def tasks(filter: TaskFilter = "all", limit: Annotated[int, Query(ge=1, le=100)] = 50):
        rows, total = store.filtered(today_moscow(), filter, limit)
        return TaskList(tasks=[TaskView.model_validate(row) for row in rows], total=total)

    @api.post("/api/tasks", response_model=TaskView, status_code=201, dependencies=[Depends(authenticate)])
    def create_task(change: TaskCreate):
        return TaskView.model_validate(store.create_manual(**change.model_dump()))

    @api.patch("/api/tasks/{task_id}", response_model=TaskView, dependencies=[Depends(authenticate)])
    def edit_task(task_id: Annotated[int, Path(ge=1, le=2**63 - 1)], change: TaskEdit):
        fields = change.model_dump(exclude_unset=True, exclude={"expected_updated_at"})
        row = store.update(task_id, fields, change.expected_updated_at)
        if row is None:
            raise HTTPException(404, "Задача не найдена")
        return TaskView.model_validate(row)

    @api.get("/api/tasks/{task_id}", response_model=TaskView, dependencies=[Depends(authenticate)])
    def task(task_id: Annotated[int, Path(ge=1, le=2**63 - 1)]):
        row = store.get(task_id)
        if row is None:
            raise HTTPException(404, "Задача не найдена")
        return TaskView.model_validate(row)

    @api.patch("/api/tasks/{task_id}/status", response_model=TaskView, dependencies=[Depends(authenticate)])
    def change_status(task_id: Annotated[int, Path(ge=1, le=2**63 - 1)], change: StatusChange):
        row = store.set_status(task_id, change.status, change.expected_updated_at)
        if row is None:
            raise HTTPException(404, "Задача не найдена")
        return TaskView.model_validate(row)

    # Fixed public resources only; no arbitrary path/file endpoint or data mount.
    for route, filename, media in (("/", "index.html", "text/html"),
                                   ("/app.js", "app.js", "application/javascript"),
                                   ("/styles.css", "styles.css", "text/css")):
        # Do not expose filenames as query parameters.
        def handler_factory(filename, media):
            def serve():
                return Response(files("english_tony_bot.web").joinpath("static", filename).read_bytes(), media_type=media)
            return serve
        api.add_api_route(route, handler_factory(filename, media), methods=["GET"], include_in_schema=False)
    return api


app = create_app()
