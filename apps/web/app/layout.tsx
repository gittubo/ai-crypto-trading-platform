import type { Metadata } from "next";
import Link from "next/link";
import { connection } from "next/server";
import type { ReactNode } from "react";

export const metadata: Metadata = {
  title: "Trading Platform",
  description: "Personal crypto research and paper-trading platform",
};

export default async function RootLayout({ children }: { children: ReactNode }) {
  // Render per request: the CSP nonce set in proxy.ts only exists at request time.
  await connection();
  return (
    <html lang="en">
      <body style={{ fontFamily: "system-ui, sans-serif", margin: "2rem", maxWidth: 960 }}>
        <nav style={{ display: "flex", gap: "1rem", marginBottom: "1.5rem" }}>
          <Link href="/">Status</Link>
          <Link href="/knowledge">Sources</Link>
          <Link href="/knowledge/claims">Claims</Link>
          <Link href="/strategies">Strategies</Link>
          <Link href="/risk">Risk</Link>
          <Link href="/paper">Paper trading</Link>
          <Link href="/monitoring">Monitoring</Link>
          <Link href="/account">Account</Link>
          <Link href="/login">Sign in</Link>
        </nav>
        {children}
      </body>
    </html>
  );
}
