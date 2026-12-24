import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  // BURNRATE_STATIC=1 builds plain files for the Python package to serve (see `make dashboard`).
  output: process.env.BURNRATE_STATIC ? "export" : "standalone",
  reactStrictMode: true,
  poweredByHeader: false,
  devIndicators: false,
};

export default nextConfig;
