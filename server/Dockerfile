FROM node:24-bookworm-slim
WORKDIR /app/server
COPY server/package.json server/package-lock.json ./
RUN npm ci --omit=dev --ignore-scripts --no-audit --no-fund \
    && install -d -o node -g node -m 0700 /app/data
COPY server/src ./src
COPY schemas/work-board.schema.json /app/schemas/work-board.schema.json
COPY tools/board-contact.json /app/tools/board-contact.json
ENV AGENT_KIT_MODE=public AGENT_KIT_SQLITE_PATH=/app/data/work-board.sqlite
USER node
EXPOSE 8080
HEALTHCHECK --interval=10s --timeout=3s CMD ["node", "-e", "fetch('http://127.0.0.1:8080/health').then(r=>{if(!r.ok)process.exitCode=1}).catch(()=>process.exitCode=1)"]
ENTRYPOINT ["node", "src/main.ts", "--packaged"]
