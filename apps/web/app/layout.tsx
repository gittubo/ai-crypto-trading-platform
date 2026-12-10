import type { Metadata } from "next";
import Link from "next/link";
import type { ReactNode } from "react";

export const metadata: Metadata = {
  title: "Trading Platform",
  description: "Personal crypto research and paper-trading platform",
};

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="en">
      <body style={{ fontFamily: "system-ui, sans-serif", margin: "2rem", maxWidth: 960 }}>
        <nav style={{ display: "flex", gap: "1rem", marginBottom: "1.5rem" }}>
          <Link href="/">Status</Link>
          <Link href="/knowledge">Sources</Link>
          <Link href="/knowledge/claims">Claims</Link>
          <Link href="/login">Sign in</Link>
        </nav>
        {children}
      </body>
    </html>
  );
}
