import type { Metadata } from "next";
import type { ReactNode } from "react";
import "./workspace.css";

export const metadata: Metadata = {
  title: "Eureka",
  description: "Eureka 私有科研工作台",
};

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="zh-CN">
      <body>{children}</body>
    </html>
  );
}
