import type { ReactNode } from "react";
import { cookies } from "next/headers";
import { logout } from "./actions";
import { TOKEN_COOKIE } from "./api";
import "./globals.css";

export const metadata = { title: "AI PR Review" };

export default async function Layout({ children }: { children: ReactNode }) {
  const loggedIn = (await cookies()).has(TOKEN_COOKIE);
  return (
    // Browser extensions (password managers, Grammarly) add attributes to these
    // before hydration; React would report them as a mismatch.
    <html lang="en" suppressHydrationWarning>
      <body suppressHydrationWarning>
        <header>
          <a href="/"><b>AI PR Review</b></a>
          {loggedIn && <nav><a href="/">Queue</a> <a href="/history">History</a> <a href="/costs">Costs</a></nav>}
          {loggedIn && <form action={logout}><button>Logout</button></form>}
        </header>
        <main>{children}</main>
      </body>
    </html>
  );
}
