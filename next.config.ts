import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  async redirects() {
    const destination = 'https://www.nexdoor.sg/homevalue';
    return ['/', '/free-property-valuation-singapore'].map(source => ({
      source,
      has: [{ type: 'host' as const, value: 'homevalue\\.nexdoor\\.sg' }],
      destination,
      permanent: false,
    }));
  },
};

export default nextConfig;
