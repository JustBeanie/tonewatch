import { Suspense, useEffect, useState } from "react";
import { NavLink, Outlet, useNavigate } from "react-router";
import { request } from "../api/client";
export function Shell() {
    const [dark, setDark] = useState(() => localStorage.getItem("tonewatch-theme") === "dark");
    const nav = useNavigate();
    useEffect(() => {
        document.documentElement.dataset.theme = dark ? "dark" : "light";
        localStorage.setItem("tonewatch-theme", dark ? "dark" : "light");
    }, [dark]);
    return (
        <div className="app">
            <aside className="sidebar">
                <h1>ToneWatch</h1>
                <nav aria-label="Main navigation">
                    {(
                        [
                            ["/", "Dashboard"],
                            ["/calls", "Calls"],
                            ["/map", "Map"],
                            ["/agencies", "Agencies"],
                            ["/tonesets", "Tone sets"],
                            ["/discovered-tones", "Discovered tones"],
                            ["/spectrum", "Spectrum"],
                            ["/sources", "Sources"],
                            ["/alerts", "Alerts"],
                            ["/alerts/routing", "Alert routing"],
                            ["/settings", "Settings"],
                            ["/settings/cad-feeds", "CAD feeds"],
                            ["/settings/archive", "Archive targets"],
                            ["/cad/unmatched-agencies", "Unmatched CAD agencies"],
                            ["/analyze", "Analyze"],
                            ["/admin/health", "Admin · System health"],
                            ["/admin/alerts", "Admin · Alerts"],
                            ["/admin/deliveries", "Admin · Deliveries"],
                            ["/admin/credentials", "Admin · Credentials"],
                            ["/admin/maintenance", "Admin · Maintenance"],
                            ["/admin/audit", "Admin · Audit log"],
                            ["/admin/drill", "Admin · Drill"],
                            ["/admin/config", "Admin · Config history"],
                            ["/admin/logs", "Admin · Logs & support"],
                            ["/admin/backup", "Admin · Backup"],
                            ["/admin/replay", "Admin · Replay"],
                        ] as [string, string][]
                    ).map(([to, label]) => (
                        <NavLink key={to} to={to}>
                            {label}
                        </NavLink>
                    ))}
                </nav>
                <button className="secondary" onClick={() => setDark(!dark)}>
                    {dark ? "Light theme" : "Dark theme"}
                </button>
                <button
                    className="secondary"
                    onClick={async () => {
                        await request("auth/logout", { method: "POST" });
                        nav("/login");
                    }}
                >
                    Log out
                </button>
            </aside>
            <main className="content">
                <Suspense fallback={<p role="status">Loading page…</p>}>
                    <Outlet />
                </Suspense>
            </main>
        </div>
    );
}
