import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  async redirects() {
    return ["/", "/free-property-valuation-singapore"].map((source) => ({
      source,
      has: [{ type: "host" as const, value: "homevalue[.]nexdoor[.]sg" }],
      destination: "https://www.nexdoor.sg/homevalue",
      permanent: true
    }));
  }
};

export default nextConfig;
