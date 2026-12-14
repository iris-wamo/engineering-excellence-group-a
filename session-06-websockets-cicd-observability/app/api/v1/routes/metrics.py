import secrets
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Response
from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, generate_latest

from app.core.config import settings
from app.core.exceptions import NotAuthenticatedError


def require_metrics_token(
    authorization: Annotated[str | None, Header()] = None,
) -> None:
    expected = settings.METRICS_TOKEN
    if not expected:
        return
    scheme, _, provided = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not secrets.compare_digest(
        provided.encode(), expected.encode()
    ):
        raise NotAuthenticatedError()


router = APIRouter(
    tags=["observability"],
    include_in_schema=False,
    dependencies=[Depends(require_metrics_token)],
)


@router.get("/metrics")
def metrics() -> Response:
    return Response(generate_latest(REGISTRY), media_type=CONTENT_TYPE_LATEST)
