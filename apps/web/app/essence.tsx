"use client";
import Link from "next/link";
import { usePathname } from "next/navigation";
import {
  createContext,
  useContext,
  useEffect,
  useRef,
  useState,
  type ReactNode,
} from "react";

type Language = "en" | "zh-CN";
type Preferences = {
  language: Language;
  theme: "dark" | "light";
  paused: boolean;
};
const initial: Preferences = { language: "en", theme: "dark", paused: false };
const Context = createContext({
  ...initial,
  t: (en: string, zh: string) => (initial.language === "en" ? en : zh),
  pause: () => {},
});
export const useEssence = () => useContext(Context);
export const sections = {
  explore: ["Explore", "探索"],
  discoveries: ["Discoveries", "研究发现"],
  research: ["Research", "研究"],
  methods: ["Methods", "方法"],
  network: ["Network", "网络"],
  participate: ["Participate", "参与"],
  about: ["About", "关于"],
} as const;
export type Section = keyof typeof sections;
const top = ["explore", "discoveries", "research", "network", "about"] as const;
export function Essence({ children }: { children: ReactNode }) {
  const path = usePathname(),
    [prefs, setPrefs] = useState(initial),
    [ready, setReady] = useState(false),
    [menu, setMenu] = useState(false);
  const trigger = useRef<HTMLButtonElement>(null),
    drawer = useRef<HTMLElement>(null);
  useEffect(() => {
    try {
      const saved = JSON.parse(
        localStorage.getItem("eureka.appearance") ?? "null",
      );
      if (saved)
        setPrefs({
          language: saved.language === "zh-CN" ? "zh-CN" : "en",
          theme: saved.theme === "light" ? "light" : "dark",
          paused: saved.paused === true,
        });
    } catch {
      /* Storage is optional. */
    }
    setReady(true);
  }, []);
  useEffect(() => {
    document.documentElement.lang = prefs.language;
    document.documentElement.dataset.theme = prefs.theme;
    if (ready) {
      try {
        localStorage.setItem("eureka.appearance", JSON.stringify(prefs));
      } catch {
        /* Private browsing can disable storage. */
      }
    }
  }, [prefs, ready]);
  useEffect(() => {
    if (!menu) return;
    drawer.current?.querySelector("a")?.focus();
    function close(e: KeyboardEvent) {
      if (e.key === "Escape") {
        setMenu(false);
        trigger.current?.focus();
      }
    }
    window.addEventListener("keydown", close);
    return () => window.removeEventListener("keydown", close);
  }, [menu]);
  function t(en: string, zh: string) {
    return prefs.language === "en" ? en : zh;
  }
  const links = (mobile: boolean) =>
    [
      ...top,
      ...(mobile ? (["methods", "participate", "studio"] as const) : []),
    ].map((s) => (
      <Link
        key={s}
        aria-current={path === "/" + s ? "page" : undefined}
        href={"/" + s}
        onClick={() => setMenu(false)}
      >
        {s === "studio"
          ? t("Private Studio", "私有科研空间")
          : t(sections[s][0], sections[s][1])}
      </Link>
    ));
  return (
    <Context.Provider
      value={{
        ...prefs,
        t,
        pause: () => setPrefs((p) => ({ ...p, paused: !p.paused })),
      }}
    >
      <a className="skip" href="#main-content">
        {t("Skip to content", "跳至正文")}
      </a>
      <header className="mast">
        <Link
          href="/"
          className="brand"
          aria-label={t("Eureka home", "Eureka 首页")}
          onClick={() => setMenu(false)}
        >
          {path === "/" ? <h1>Eureka</h1> : "Eureka"}
        </Link>
        <nav className="global" aria-label={t("Main navigation", "主导航")}>
          {links(false)}
        </nav>
        <div className="controls">
          <button
            data-pref="language"
            aria-label={t("Switch to Chinese", "切换为英文")}
            onClick={() =>
              setPrefs((p) => ({
                ...p,
                language: p.language === "en" ? "zh-CN" : "en",
              }))
            }
          >
            EN / 中
          </button>
          <button
            data-pref="theme"
            aria-label={t("Switch theme", "切换明暗主题")}
            aria-pressed={prefs.theme === "light"}
            onClick={() =>
              setPrefs((p) => ({
                ...p,
                theme: p.theme === "dark" ? "light" : "dark",
              }))
            }
          >
            <span aria-hidden="true">◐</span>
          </button>
          <Link className="join outline" href="/participate">
            {t("Participate", "参与")} ↗
          </Link>
          <Link className="studio-link" href="/studio">
            Studio
          </Link>
          <button
            ref={trigger}
            className="menu-toggle"
            aria-expanded={menu}
            aria-controls="mobile-nav"
            onClick={() => setMenu(!menu)}
          >
            {menu ? t("Close", "关闭") : t("Menu", "菜单")}
          </button>
        </div>
      </header>
      {menu && (
        <nav
          className="mobile-nav"
          id="mobile-nav"
          ref={drawer}
          aria-label={t("Site menu", "站点菜单")}
        >
          {links(true)}
        </nav>
      )}
      <main id="main-content" tabIndex={-1}>
        {children}
      </main>
      <footer>
        <span className="brand">Eureka</span>
        <nav aria-label={t("Footer", "页脚")}>
          <Link href="/methods">{t(...sections.methods)}</Link>
          <Link href="/about">{t(...sections.about)}</Link>
          <Link href="/studio">{t("Private Studio", "私有科研空间")}</Link>
        </nav>
      </footer>
    </Context.Provider>
  );
}
