import type { NextConfig } from "next";

// Where the Next.js server reaches the API. The browser always calls /api/...
// on this origin, and these rewrites forward it, so the session cookie stays
// first-party. Next.js fixes rewrites at build time, so for Docker this is set as
// a build argument (the api service's name on the compose network).
const apiUrl = process.env.API_INTERNAL_URL ?? "http://127.0.0.1:8000";

const config: NextConfig = {
  output: "standalone",
  poweredByHeader: false,
  async rewrites() {
    return [{ source: "/api/:path*", destination: `${apiUrl}/:path*` }];
  },
};

export default config;
