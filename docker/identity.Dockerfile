FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY docker/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY shared/eda_refresh.py identity/accounts.py identity/admin.py identity/linking.py identity/oauth.py identity/server.py identity/social.py ./
COPY identity/registration.py ./
ENV EDA_WEB_DIR=/ui
USER 1000:1000
# Check the actual runtime before making test-only shared imports available.
RUN --mount=type=bind,from=identity_ui,target=/ui/website/frontend/templates/identity,readonly \
    --mount=type=bind,target=/context,readonly \
    PYTHONPATH=/app python -P /context/tests/check_packages.py identity
RUN --mount=type=bind,from=identity_ui,target=/ui/website/frontend/templates/identity,readonly \
    --mount=type=bind,source=shared,target=/shared,readonly \
    --mount=type=bind,source=identity/test_identity.py,target=/app/test_identity.py,readonly \
    PYTHONPATH=/shared python -m unittest -v test_identity
CMD ["python", "server.py"]
