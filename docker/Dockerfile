FROM python:3.12-slim-bookworm AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONPATH=/app
WORKDIR /app
COPY docker/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY fatsecret-connector/pyproject.toml fatsecret-connector/README.md /sources/fatsecret/
COPY fatsecret-connector/src/ /sources/fatsecret/src/
COPY yandex-lavka-mcp/pyproject.toml yandex-lavka-mcp/README.md yandex-lavka-mcp/LICENSE /sources/lavka/
COPY yandex-lavka-mcp/src/ /sources/lavka/src/
RUN pip install --no-cache-dir --no-deps /sources/fatsecret /sources/lavka \
    && groupadd --gid 10001 app && useradd --uid 10001 --gid app --create-home app \
    && mkdir -p /backups && chown app:app /backups
COPY pantry-mcp/__init__.py pantry-mcp/server.py pantry-mcp/migrate.py pantry-mcp/migrate_owner.py /app/pantry/
COPY shared/eda_state.py shared/eda_users.py shared/eda_access.py shared/eda_oauth.py shared/eda_lavka.py shared/eda_invites.py shared/eda_fatsecret_setup.py /app/
COPY shared/eda_refresh.py shared/eda_mcp_roles.py shared/eda_local_mcp.py shared/eda_workers.py shared/eda_products.py /app/
COPY shared/foods.csv /app/
COPY shared/eda_culinary.py /app/
COPY shared/culinary/forms.csv shared/culinary/groups.csv shared/culinary/ingredients.csv /app/culinary/
COPY shared/eda_mail.py shared/eda_registration.py /app/
COPY shared/eda_menu_preferences.py shared/eda_menu_profile.py shared/eda_nutrition_goals.py /app/
COPY shared/eda_recipe_lines.py shared/eda_recipe_mapping.py /app/
COPY shared/unitools/decisions.csv shared/unitools/families.csv shared/unitools/README.md /app/unitools/
COPY shared/eda_recipes.py shared/eda_unitools.py /app/
COPY shared/eda_shopping.py /app/
COPY yandex-lavka-mcp/scripts/import_cookies.py /sources/lavka/scripts/
COPY meals-mcp/__init__.py meals-mcp/server.py meals-mcp/nutrition.py meals-mcp/backfill.py meals-mcp/recipes.py /app/meals/
COPY meals-mcp/variants.py meals-mcp/variant_rules.json /app/meals/
COPY meals-mcp/cp_sat.py meals-mcp/optimizer.py meals-mcp/verification.py /app/meals/
USER app
RUN --mount=type=bind,target=/context,readonly \
    python -P /context/tests/check_packages.py runtime
CMD ["python", "/app/pantry/server.py"]

FROM runtime AS tests
USER root
RUN pip install --no-cache-dir pytest==8.4.2 pytest-asyncio==1.2.0 respx==0.22.0 jsonschema==4.26.0
# CI places non-sensitive probes in captures, packages and tests.
RUN --mount=type=bind,target=/context,readonly \
    test -f /context/docker/requirements.txt && test -z "$(find /context -name 'eda_exclude_probe.*' -print -quit)"
# .dockerignore admits each test separately. Keep shared fixtures directly in /tests.
COPY pantry-mcp/test_*.py /tests/pantry/
COPY meals-mcp/test_*.py /tests/meals/
COPY fatsecret-connector/tests/*.py /tests/fatsecret/tests/
COPY yandex-lavka-mcp/tests/*.py /tests/lavka/tests/
COPY yandex-lavka-mcp/scripts/solve_captcha.py yandex-lavka-mcp/scripts/smoke.py /tests/lavka/scripts/
COPY tests/*.py tests/mcp_inputs.json /tests/
COPY contracts/menu/v1/schema.json contracts/menu/v1/examples.json contracts/menu/v1/recipes.json /contracts/menu/v1/
USER app
RUN --mount=type=bind,target=/context,readonly \
    python -P /context/tests/check_packages.py tests
CMD ["python", "/tests/test_stack.py"]
