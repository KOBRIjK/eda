FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY docker/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY identity/accounts.py identity/admin.py identity/oauth.py identity/server.py identity/social.py identity/page.html ./
USER 1000:1000
RUN --mount=type=bind,source=shared,target=/shared,readonly \
    --mount=type=bind,source=identity/test_identity.py,target=/app/test_identity.py,readonly \
    PYTHONPATH=/shared python -m unittest -v test_identity
CMD ["python", "server.py"]
