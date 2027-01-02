# The dashboard (FR-30) as a compose service (FR-25): next build, then next start.
# API_URL is read at run time, server-side only (docker-compose.yml sets it).
FROM node:22-alpine
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci
COPY . .
RUN npm run build
ENV NODE_ENV=production
EXPOSE 3000
CMD ["npx", "next", "start", "-p", "3000"]
