FROM node:24-bookworm-slim
WORKDIR /app
COPY identity/package.json identity/pnpm-lock.yaml ./
RUN npm install -g pnpm@11.25.0 && pnpm install --frozen-lockfile --ignore-scripts
COPY identity/*.mjs ./
RUN node --test
ENV NODE_ENV=production
USER node
CMD ["node", "server.mjs"]
