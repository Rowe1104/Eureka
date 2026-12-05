import type { Metadata } from "next";
import type { ReactNode } from "react";
import { Essence } from "./essence";
import "./workspace.css";
export const metadata: Metadata = {
  title: "Eureka · Intelligence Observatory",
  description:
    "An observatory for evidence and mechanisms of general intelligence.",
  robots: { index: false, follow: false },
};
export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="en" data-theme="dark">
      <body>
        <Essence>{children}</Essence>
      </body>
    </html>
  );
}
