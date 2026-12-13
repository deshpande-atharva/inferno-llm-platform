import type { NextConfig } from "next";

// Static export: `next build` writes out/, served by nginx locally (the "alb"
// proxy routes / here and /v1/* to the gateway) and by CloudFront from S3 on
// AWS. trailingSlash gives out/chat/index.html, which nginx serves directly
// and CloudFront serves through a small URI-rewrite function.
//
// `npm run dev` (port 3000, e.g. on the Mac) proxies the API and the dev
// issuer so the browser sees ONE origin, as it does behind the alb/CloudFront.
const GATEWAY = process.env.INFERNO_DEV_GATEWAY ?? "http://127.0.0.1:8000";
const ISSUER = process.env.INFERNO_DEV_ISSUER ?? "http://127.0.0.1:9000";

const config: NextConfig = {
  output: "export",
  trailingSlash: true,
  reactStrictMode: true,
  images: { unoptimized: true },
  ...(process.env.NODE_ENV === "development"
    ? {
        async rewrites() {
          return [
            { source: "/v1/:path*", destination: `${GATEWAY}/v1/:path*` },
            { source: "/idp/:path*", destination: `${ISSUER}/idp/:path*` },
          ];
        },
      }
    : {}),
};

export default config;
