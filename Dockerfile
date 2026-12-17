FROM public.ecr.aws/docker/library/python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

COPY requirements.txt .
RUN pip install --no-cache-dir --require-hashes -r requirements.txt

RUN groupadd --gid 10001 bartender && useradd --uid 10001 --gid bartender --no-create-home bartender

COPY . .

ARG APP_COMMIT=unknown
ENV APP_COMMIT=$APP_COMMIT
LABEL org.opencontainers.image.revision=$APP_COMMIT

ENTRYPOINT ["python", "scripts/container_entrypoint.py"]
CMD ["python", "bot.py"]
