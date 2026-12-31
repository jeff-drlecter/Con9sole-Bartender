# Builder is pinned independently. Only the stripped IPC client enters the runtime.
FROM docker.io/library/buildpack-deps:trixie@sha256:9ee2912b56201d736f585ef31f2ded84cd003b072c500d771d754d02c7f66dcc AS resident_build
COPY scripts/resident_sender.c /src/sender.c
RUN cc -std=c11 -Os -Wall -Wextra -Werror -D_FORTIFY_SOURCE=3 -fstack-protector-strong \
    -fPIE -pie -Wl,-z,relro,-z,now -s /src/sender.c -o /resident-sender -lcrypto -lz

FROM public.ecr.aws/docker/library/python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

COPY requirements.txt .
RUN pip install --no-cache-dir --require-hashes -r requirements.txt

RUN groupadd --gid 10001 bartender && useradd --uid 10001 --gid bartender --no-create-home bartender

COPY . .
COPY --from=resident_build --chmod=0555 /resident-sender /usr/local/bin/resident-sender
RUN ldd /usr/local/bin/resident-sender > /tmp/sender-libs && ! grep -q "not found" /tmp/sender-libs && rm /tmp/sender-libs

ARG APP_COMMIT=unknown
ENV APP_COMMIT=$APP_COMMIT
LABEL org.opencontainers.image.revision=$APP_COMMIT

ENTRYPOINT ["python", "scripts/container_entrypoint.py"]
CMD ["python", "bot.py"]
