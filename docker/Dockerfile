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
COPY pantry-mcp/server.py pantry-mcp/migrate.py pantry-mcp/migrate_owner.py /app/pantry/
COPY shared/eda_state.py shared/eda_users.py shared/eda_access.py shared/eda_oauth.py shared/eda_lavka.py shared/eda_invites.py shared/eda_fatsecret_setup.py /app/
COPY shared/eda_refresh.py shared/eda_mcp_roles.py shared/eda_local_mcp.py shared/eda_workers.py shared/eda_products.py /app/
COPY shared/foods.csv /app/
COPY shared/eda_culinary.py /app/
COPY shared/culinary/forms.csv shared/culinary/groups.csv shared/culinary/ingredients.csv /app/culinary/
COPY shared/eda_mail.py shared/eda_registration.py /app/
COPY shared/eda_menu_preferences.py shared/eda_menu_profile.py /app/
COPY shared/eda_recipe_lines.py shared/eda_recipe_mapping.py /app/
COPY shared/unitools/decisions.csv shared/unitools/families.csv shared/unitools/README.md /app/unitools/
COPY shared/eda_recipes.py shared/eda_unitools.py /app/
COPY shared/eda_shopping.py /app/
COPY yandex-lavka-mcp/scripts/import_cookies.py /sources/lavka/scripts/
COPY meals-mcp/server.py meals-mcp/nutrition.py meals-mcp/backfill.py meals-mcp/recipes.py /app/meals/
COPY meals-mcp/cp_sat.py meals-mcp/optimizer.py /app/meals/
USER app
CMD ["python", "/app/pantry/server.py"]

FROM runtime AS tests
USER root
RUN pip install --no-cache-dir pytest==8.4.2 pytest-asyncio==1.2.0 respx==0.22.0 jsonschema==4.26.0
# CI places non-sensitive probes in captures, packages and tests.
RUN --mount=type=bind,target=/context,readonly \
    test -f /context/docker/requirements.txt && test -z "$(find /context -name 'eda_exclude_probe.*' -print -quit)"
COPY pantry-mcp/test_server.py /tests/pantry/test_server.py
COPY fatsecret-connector/tests/*.py /tests/fatsecret/tests/
COPY yandex-lavka-mcp/tests/*.py /tests/lavka/tests/
COPY yandex-lavka-mcp/scripts/solve_captcha.py yandex-lavka-mcp/scripts/smoke.py /tests/lavka/scripts/
COPY tests/test_stack.py tests/test_users.py tests/test_access.py tests/test_personal.py tests/test_lavka_owner.py /tests/
COPY tests/test_culinary.py /tests/
COPY tests/test_recipe_lines.py tests/test_recipe_mapping.py /tests/
COPY tests/test_mcp_roles.py tests/test_local_mcp.py tests/test_unitools.py /tests/
COPY tests/mcp_contract.py tests/mcp_inputs.json /tests/
COPY contracts/menu/v1/schema.json contracts/menu/v1/examples.json contracts/menu/v1/recipes.json /contracts/menu/v1/
COPY tests/test_menu_contract.py tests/test_menu_preferences.py /tests/
COPY tests/test_recipes.py /tests/
COPY tests/test_shopping.py /tests/
COPY meals-mcp/test_server.py /tests/meals/test_server.py
COPY meals-mcp/test_optimizer.py /tests/meals/test_optimizer.py
USER app
CMD ["python", "/tests/test_stack.py"]
