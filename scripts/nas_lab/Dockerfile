# Only build from an offline, already provisioned test image and the archive in docs/NAS_LAB.md.
ARG LAB_BASE
FROM ${LAB_BASE}
ARG LAB_SHA
USER 0:0
WORKDIR /lab
RUN mkdir -m 0700 /synthetic && chown 10001:10001 /synthetic && printf '%s' "$LAB_SHA" > REVISION
COPY requirements.txt ./
COPY core/__init__.py core/gateway_reader.py core/live_voice.py core/voice_probe_ipc.py core/json_storage.py core/
COPY tests/test_gateway_reader.py tests/test_live_voice.py tests/
COPY scripts/nas_lab/*.py scripts/nas_lab/
USER 10001:10001
ENTRYPOINT ["python", "-IBu", "/lab/scripts/nas_lab/run.py"]
CMD ["disabled"]
