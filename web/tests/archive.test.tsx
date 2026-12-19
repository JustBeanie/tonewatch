import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, Route, Routes } from "react-router";
import { ArchiveTargets } from "../src/features/archive/ArchiveTargets";
import { Health } from "../src/features/admin/Health";
import { Deliveries } from "../src/features/admin/Deliveries";
import { CallDetail } from "../src/features/calls/Calls";

const request = vi.hoisted(() => vi.fn());
vi.mock("../src/api/client", () => ({ request }));
vi.mock("../src/lib/ws", () => ({
    useWsEvents: () => undefined,
    useSubscription: () => undefined,
    useConnectionStatus: () => "connected",
}));

const STORED = {
    id: "offsite",
    name: "Offsite",
    type: "s3",
    enabled: true,
    retention: "copy",
    bucket: "calls",
    region: "us-east-1",
    endpoint_url: "https://s3.example.test",
    path_style: true,
    access_key_id: "EXAMPLEKEY",
    secret_access_key: "[REDACTED]",
    allow_private_endpoint: false,
    allow_insecure_http: false,
    filters: { sources: [], tone_sets: [], agencies: [], skip_drills: true },
    concurrency: 2,
};

function bodyOf(path: string, method: string): Record<string, unknown> {
    const call = request.mock.calls.find(
        ([called, init]) => called === path && (init as RequestInit | undefined)?.method === method,
    );
    expect(call).toBeDefined();
    return JSON.parse(String((call![1] as RequestInit).body)) as Record<string, unknown>;
}

afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    vi.restoreAllMocks();
    window.history.replaceState({}, "", "/");
});

describe("archive target editor", () => {
    it("creates an S3 target with write-only credentials", async () => {
        request.mockImplementation(async (path: string) =>
            path === "archive-targets" ? [] : { ok: true },
        );
        render(<ArchiveTargets />);
        fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Bucket" } });
        fireEvent.change(screen.getByLabelText("Bucket"), { target: { value: "calls" } });
        fireEvent.change(screen.getByLabelText("Access key ID"), { target: { value: "AKID" } });
        const secret = screen.getByLabelText("Secret access key (write-only)");
        expect(secret).toHaveAttribute("type", "password");
        fireEvent.change(secret, { target: { value: "invented-secret" } });
        fireEvent.click(screen.getByLabelText("Path-style addressing"));
        fireEvent.change(screen.getByLabelText("Retention"), { target: { value: "offload" } });
        fireEvent.click(screen.getByRole("button", { name: "Save target" }));
        await screen.findByText("Target saved");
        const body = bodyOf("archive-targets", "POST");
        expect(body).toMatchObject({
            type: "s3",
            name: "Bucket",
            bucket: "calls",
            access_key_id: "AKID",
            secret_access_key: "invented-secret",
            path_style: true,
            retention: "offload",
            enabled: true,
        });
    });

    it("edits a stored target and sends the masked secret back unchanged", async () => {
        request.mockImplementation(async (path: string) =>
            path === "archive-targets" ? [STORED] : STORED,
        );
        render(<ArchiveTargets />);
        const card = await screen.findByTestId("archive-target-offsite");
        expect(card).toHaveTextContent("Credentials are write-only");
        expect(card).not.toHaveTextContent("[REDACTED]");
        fireEvent.click(within(card).getByRole("button", { name: "Edit" }));
        const secret = screen.getByLabelText("Secret access key (write-only)");
        expect(secret).toHaveValue("");
        expect(secret).toHaveAttribute("placeholder", "Stored (leave blank to keep)");
        fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Renamed" } });
        fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
        await screen.findByText("Target updated");
        const body = bodyOf("archive-targets/offsite", "PUT");
        expect(body.secret_access_key).toBe("[REDACTED]");
        expect(body.name).toBe("Renamed");
        expect(body.filters).toEqual(STORED.filters);
        expect(body.concurrency).toBe(2);
    });

    it("shows Google Drive fields for each auth mode", async () => {
        request.mockResolvedValue([]);
        render(<ArchiveTargets />);
        fireEvent.change(screen.getByLabelText("Type"), { target: { value: "gdrive" } });
        expect(screen.getByLabelText("Service account key (JSON) (write-only)")).toBeVisible();
        expect(screen.getByLabelText("Shared Drive ID")).toBeVisible();
        expect(screen.queryByLabelText("Refresh token (write-only)")).not.toBeInTheDocument();
        fireEvent.change(screen.getByLabelText("Google auth"), {
            target: { value: "refresh_token" },
        });
        expect(screen.getByLabelText("OAuth client ID")).toBeVisible();
        expect(screen.getByLabelText("Refresh token (write-only)")).toBeVisible();
        expect(screen.queryByLabelText("Shared Drive ID")).not.toBeInTheDocument();
    });

    it("toggles, deletes and reports errors", async () => {
        request.mockImplementation(async (path: string, init?: RequestInit) => {
            if (path === "archive-targets") return [STORED];
            if (init?.method === "DELETE")
                throw Object.assign(new Error("x"), { body: { detail: "delete refused" } });
            return STORED;
        });
        vi.spyOn(window, "confirm").mockReturnValue(true);
        render(<ArchiveTargets />);
        const card = await screen.findByTestId("archive-target-offsite");
        fireEvent.click(within(card).getByRole("button", { name: "Disable" }));
        await waitFor(() => expect(bodyOf("archive-targets/offsite", "PUT").enabled).toBe(false));
        fireEvent.click(within(card).getByRole("button", { name: "Delete" }));
        await screen.findByText("delete refused");
    });

    it("runs test connection and shows the redacted result", async () => {
        request.mockImplementation(async (path: string) => {
            if (path === "archive-targets") return [STORED];
            return { ok: false, error: "S3 PUT returned HTTP 403 AccessDenied", elapsed_ms: 4 };
        });
        render(<ArchiveTargets />);
        const card = await screen.findByTestId("archive-target-offsite");
        fireEvent.click(within(card).getByRole("button", { name: "Test connection" }));
        expect(await within(card).findByRole("status")).toHaveTextContent(
            "S3 PUT returned HTTP 403 AccessDenied",
        );
        expect(request).toHaveBeenCalledWith("archive-targets/offsite/test", { method: "POST" });
        request.mockImplementation(async (path: string) =>
            path === "archive-targets" ? [STORED] : { ok: true, error: null },
        );
        fireEvent.click(within(card).getByRole("button", { name: "Test connection" }));
        await within(card).findByText("Connection works");
    });

    it("previews a backfill before queueing it", async () => {
        request.mockImplementation(async (path: string) => {
            if (path === "archive-targets") return [STORED];
            if (path.endsWith("/preview"))
                return { calls: 3, bytes: 3072, existing: 1, filtered: 2, queued: 0 };
            return { calls: 3, bytes: 3072, existing: 1, filtered: 2, queued: 3 };
        });
        render(<ArchiveTargets />);
        await screen.findByTestId("archive-target-offsite");
        const section = screen.getByRole("region", { name: "Backfill" });
        const preview = within(section).getByRole("button", { name: "Preview" });
        expect(preview).toBeDisabled();
        fireEvent.change(within(section).getByLabelText("Target"), {
            target: { value: "offsite" },
        });
        fireEvent.change(within(section).getByLabelText("From"), {
            target: { value: "2026-03-01" },
        });
        fireEvent.change(within(section).getByLabelText("To"), {
            target: { value: "2026-03-02" },
        });
        fireEvent.click(preview);
        expect(await within(section).findByRole("status")).toHaveTextContent(
            "3 calls, 3.0 KB to upload (1 already queued, 2 filtered out)",
        );
        expect(request).not.toHaveBeenCalledWith(
            "archive-targets/offsite/backfill",
            expect.anything(),
        );
        const range = bodyOf("archive-targets/offsite/backfill/preview", "POST");
        expect(new Date(String(range.since)).getDate()).toBe(1);
        expect(new Date(String(range.until)).getDate()).toBe(2);
        fireEvent.click(within(section).getByRole("button", { name: "Queue 3 calls" }));
        await screen.findByText("Queued 3 calls");
        bodyOf("archive-targets/offsite/backfill", "POST");
    });
});

describe("archive health, delivery log and call status", () => {
    it("shows per-target archive health", async () => {
        request.mockResolvedValue({
            generated_at: "2026-01-01T00:00:00Z",
            sources: [],
            service: { subscribers: [] },
            storage: { retention_forecast: { days_until_full: null } },
            outputs: [],
            cad_feeds: [],
            archive: [
                {
                    id: "offsite",
                    name: "Offsite",
                    type: "s3",
                    enabled: true,
                    retention: "offload",
                    queue_depth: 4,
                    bytes_pending: 2048,
                    oldest_pending_age_s: 3700,
                    last_success_at: null,
                    last_error: "S3 HEAD returned HTTP 503",
                    consecutive_failures: 3,
                },
            ],
            build: { version: "0.0.0", build: null, uptime_s: 1 },
        });
        render(<Health />);
        const row = await screen.findByTestId("health-archive-offsite");
        expect(row).toHaveTextContent("Offsite");
        expect(row).toHaveTextContent("2.0 KB");
        expect(row).toHaveTextContent("1h 01m 40s");
        expect(row).toHaveTextContent("S3 HEAD returned HTTP 503");
    });

    it("lists archive uploads under the archive kind and retries a failed job", async () => {
        window.history.replaceState({}, "", "/admin/deliveries?kind=archive");
        request.mockImplementation(async (path: string) => {
            if (path.startsWith("admin/archive-attempts"))
                return {
                    items: [
                        {
                            id: 1,
                            job_id: 7,
                            call_id: "call-1",
                            target_id: "offsite",
                            object_key: "a/b/c",
                            bytes: 0,
                            status: "failed",
                            ok: false,
                            error: "S3 PUT returned HTTP 403",
                            created_at: "2026-01-01T00:00:00Z",
                        },
                    ],
                    next_cursor: null,
                };
            if (path.startsWith("admin/alert-attempts")) return { items: [], next_cursor: null };
            return { ok: true };
        });
        vi.spyOn(window, "confirm").mockReturnValue(true);
        render(<Deliveries />);
        await screen.findByText("S3 PUT returned HTTP 403");
        expect(request.mock.calls[0]?.[0]).toBe("admin/archive-attempts?");
        expect(screen.queryByLabelText("Phase")).not.toBeInTheDocument();
        fireEvent.click(screen.getByRole("button", { name: "Retry" }));
        await screen.findByText("Archive upload queued again");
        expect(request).toHaveBeenCalledWith("admin/archive-jobs/7/retry", { method: "POST" });
        fireEvent.change(screen.getByLabelText("Kind"), { target: { value: "" } });
        await waitFor(() =>
            expect(request.mock.calls.at(-1)?.[0]).toMatch(/^admin\/alert-attempts/),
        );
    });

    it("shows where an offloaded recording was archived", async () => {
        request.mockResolvedValue({
            id: "call-1",
            started_at: "2026-01-01T00:00:00Z",
            source_id: "radio",
            status: "recorded",
            tone_sets: [],
            recordings: [
                {
                    id: 3,
                    format: "mp3",
                    url: "/api/recordings/3",
                    archived_target_id: "offsite",
                },
            ],
            archive: [
                {
                    target_id: "offsite",
                    target_name: "Offsite",
                    status: "done",
                    completed_at: "2026-01-01T00:05:00Z",
                },
            ],
            alert_attempts: [],
            cad_incidents: [],
            transcript: null,
        });
        render(
            <MemoryRouter initialEntries={["/calls/call-1"]}>
                <Routes>
                    <Route path="/calls/:id" element={<CallDetail />} />
                </Routes>
            </MemoryRouter>,
        );
        expect(await screen.findByText(/Archived to Offsite/)).toBeInTheDocument();
        expect(screen.getByRole("region", { name: "Archive" })).toHaveTextContent(
            "Offsite: archived at 2026-01-01T00:05:00Z",
        );
    });
});
