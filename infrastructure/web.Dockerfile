FROM node:22-alpine@sha256:c610fcdfb1d5b4740dd70c284ed3cb16bb857e0f7166196e36a5501df7a3aa32 AS build
WORKDIR /app
ENV NEXT_TELEMETRY_DISABLED=1 PHI_API_URL=http://api:8000
COPY src/web/package*.json ./
RUN npm ci --no-audit
COPY src/web/ ./
RUN npm run build && npm prune --omit=dev --no-audit

FROM node:22-alpine@sha256:c610fcdfb1d5b4740dd70c284ed3cb16bb857e0f7166196e36a5501df7a3aa32
WORKDIR /app
ENV NODE_ENV=production NEXT_TELEMETRY_DISABLED=1 PHI_API_URL=http://api:8000
RUN apk add --no-cache nftables=1.1.6-r1
COPY --from=build --chown=node:node /app/ /app/
COPY infrastructure/start-web.sh infrastructure/start-local.mjs ./
CMD ["sh", "/app/start-web.sh"]
