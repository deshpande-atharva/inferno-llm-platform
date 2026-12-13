# Inferno web UI: Next.js static export served by nginx.
# Locally the "alb" proxy sends / here and /v1/* to the gateway (like CloudFront
# with an S3 origin and an ALB origin on AWS, where this image is not used: the
# same out/ directory is uploaded to the site bucket).

FROM --platform=linux/amd64 node:22-alpine AS build
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY . .
RUN npm run build

FROM --platform=linux/amd64 nginx:1.27-alpine
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /app/out /usr/share/nginx/html
EXPOSE 3000
HEALTHCHECK --interval=10s --timeout=3s --retries=6 CMD wget -q -O /dev/null http://127.0.0.1:3000/login/ || exit 1
