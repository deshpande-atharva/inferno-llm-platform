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
          return {
            // public/config.json registers the alb origin (127.0.0.1:8080); dev
            // mode on :3000 has its own registered URIs in config.dev.json.
            beforeFiles: [{ source: "/config.json", destination: "/config.dev.json" }],
            afterFiles: [
              { source: "/v1/:path*", destination: `${GATEWAY}/v1/:path*` },
              { source: "/idp/:path*", destination: `${ISSUER}/idp/:path*` },
            ],
            fallback: [],
          };
        },
      }
    : {}),
};

export default config;
